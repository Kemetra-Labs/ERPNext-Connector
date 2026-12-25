# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""The ``drawer_cash`` leg (RTV-111; posting feed 1.24.0-draft): one drawer cash fact of a shift as one submitted
ERPNext Journal Entry ("Cash Entry"), exactly once, verified, never faked.

Pure orchestration over an injected :class:`DrawerCashPort` (``frappe_drawer_cash_port`` in production). What it
guarantees (design version 3, 2026-12-24):

  - ``in`` (cash put in, or a count that is over) debits Cash and credits the account of the reason; ``out`` (cash
    taken out, or a count that is short) is the reverse. Cash is the account behind the Mode of Payment mapped to
    ``cash``, the one sales use; the other account comes from the drawer cash map (``drawer_cash_map``);
  - the entry is dated on the work item's ``businessDate``. A closed period is refused, the date is never moved;
  - exactly once by the provenance key, across Draft, submitted and cancelled entries. The key is looked up before
    anything can refuse the item, so an entry that exists, or whose lookup failed, is never refused. A repeat is
    compared on the date, the amount, the currency and the side of Cash. Its accounts are the ones it was posted with,
    so a later change of the settings never disturbs it. Cash is always the entry's FIRST row;
  - after the write the ledger must show exactly the two rows of the entry. A mismatch on a persisted entry is
    ``reconciliation_required``, never a false ``posted``;
  - whatever goes wrong between the write and its commit, the entry is taken back first. "Try later" therefore means
    that this run left nothing behind, or that Backend-Core did not confirm the answer about a committed entry
    (``ack_sender``): the next offer finds it and answers again;
  - when the Posting Log, the commit or the taking back fails, and when the connection to the database is lost, the leg
    says nothing and the error ends the run (as in the sale legs): the item stays pending, and the next offer finds the
    entry or posts it. The job's time limit does the same for every leg (``job_time_limit``).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Protocol

from ..drawer_cash_map import (
	DrawerAccount,
	DrawerAccountFacts,
	DrawerCashMapError,
	DrawerCompany,
	account_problem,
	map_key,
	parse_drawer_cash_map,
)
from .contracts import DrawerCashPosting, ErpnextDocumentRef, OutcomeAckRequest, PostingWorkItem
from .idempotency import IdempotencyStore
from .transfer_flow import _Acker, _record
from .transport import PostingFeedClient

JOURNAL_ENTRY = "Journal Entry"
VOUCHER_TYPE = "Cash Entry"
SOURCE_SYSTEM = "retail-tower"
# Refusal code -> ack category; every other code is ``validation``.
_ACK_CATEGORY = {"unmapped_account": "unmapped_account", "closed_period": "closed_period"}


class DrawerCashTransient(Exception):
	"""Nothing was decided; Backend-Core offers the item again."""


class DrawerCashUnanswered(Exception):
	"""What the site holds is not known. Nothing may be said about the item in this run."""


class DrawerCashRefused(Exception):
	"""The item can't post as it is, and nothing was written."""

	def __init__(self, code: str, message: str) -> None:
		super().__init__(f"{code}: {message}")
		self.code = code
		self.message = message


class DrawerCashDuplicateProvenance(Exception):
	"""The unique provenance index refused the insert: an entry with this key exists."""


@dataclass(frozen=True)
class EntryRow:
	account: str
	currency: str
	net: Decimal  # debit less credit


@dataclass(frozen=True)
class ExistingEntry:
	"""One Journal Entry found by provenance (Draft, submitted or cancelled), its rows in their stored order."""

	name: str
	docstatus: int
	posting_date: str
	rows: tuple[EntryRow, ...]
	in_flight: bool = False
	failure: str | None = None


class DrawerCashPort(Protocol):
	def indexes_ready(self) -> bool: ...

	def writer_ready(self) -> bool: ...

	def existing_entries(self, source_system: str, external_id: str) -> list[ExistingEntry]: ...

	def company(self, day: date) -> DrawerCompany: ...

	def amount_precision(self, currency: str) -> int: ...

	def map_rows(self) -> Iterable: ...

	def account_facts(self, row: DrawerAccount, company: str, day: date) -> DrawerAccountFacts | None: ...

	def submit(self, payload: dict) -> str: ...

	def undo(self) -> None: ...

	def ledger_effect(self, name: str) -> dict[str, Decimal]: ...

	def commit(self) -> None: ...

	def log_undecided(self, message: str) -> None: ...


# ---------------------------------------------------------------------------------------------
# Pure rules
# ---------------------------------------------------------------------------------------------


def provenance_key(body: DrawerCashPosting) -> str:
	return f"drawer_cash:{body.fact}:{body.movement_ref or body.shift_ref}"


def shape_problem(work_item: PostingWorkItem, body: DrawerCashPosting) -> str | None:
	if work_item.source_system != SOURCE_SYSTEM:
		return f"sourceSystem {work_item.source_system!r} is not {SOURCE_SYSTEM!r}"
	expected = provenance_key(body)
	if work_item.external_id != expected:
		return f"externalId {work_item.external_id!r} is not the provenance key {expected!r}"
	try:
		valid = date.fromisoformat(work_item.business_date).isoformat() == work_item.business_date
	except ValueError:
		valid = False
	return None if valid else f"businessDate {work_item.business_date!r} is not a YYYY-MM-DD date"


def cash_change(body: DrawerCashPosting) -> Decimal:
	"""What the fact does to Cash: positive for cash that came in."""
	amount = Decimal(body.amount)
	return amount if body.direction == "in" else -amount


def entry_mismatch(doc: ExistingEntry, business_date: str, body: DrawerCashPosting) -> str | None:
	"""Why a stored entry is not this fact. The accounts are not compared (see the module note)."""
	if doc.posting_date != business_date:
		return f"{doc.name} is dated {doc.posting_date}, not {business_date}"
	if len(doc.rows) != 2:
		return f"{doc.name} has {len(doc.rows)} rows, not 2"
	currencies = {row.currency for row in doc.rows}
	if currencies != {body.currency_code}:
		return f"{doc.name} is in {', '.join(sorted(currencies))}, the fact is in {body.currency_code}"
	change = cash_change(body)
	if (doc.rows[0].net, doc.rows[1].net) != (change, -change):
		return f"{doc.name} changes Cash by {doc.rows[0].net}, the fact by {change}"
	return None


def build_entry(
	work_item: PostingWorkItem,
	body: DrawerCashPosting,
	*,
	company: DrawerCompany,
	cash_account: str,
	counter: DrawerAccount,
) -> dict:
	change = cash_change(body)
	what = f"movement {body.movement_ref} ({body.reason_code})" if body.movement_ref else "count at close"
	remark = f"Retail Tower drawer cash {body.direction}: {what}, shift {body.shift_ref}. Till time {body.occurred_at}."
	if body.date_corrected:
		remark += f" The till's clock was wrong (before the books start), so this entry is dated {work_item.business_date}."
	return {
		"doctype": JOURNAL_ENTRY,
		"voucher_type": VOUCHER_TYPE,
		"company": company.name,
		"posting_date": work_item.business_date,
		# `remark` is on the form and in the ledger; ERPNext hides `user_remark`. The flag keeps ERPNext from rewriting it.
		"custom_remark": 1,
		"remark": remark,
		"rt_source_system": work_item.source_system,
		"rt_external_id": work_item.external_id,
		"accounts": [
			# Cash first: entry_mismatch relies on it.
			_row(cash_account, change, company.default_cost_center or counter.cost_center),
			_row(counter.account, -change, counter.cost_center or company.default_cost_center),
		],
	}


def _row(account: str, net: Decimal, cost_center: str | None) -> dict:
	return {
		"account": account,
		"debit_in_account_currency": str(max(net, Decimal(0))),
		"credit_in_account_currency": str(max(-net, Decimal(0))),
		"cost_center": cost_center,
	}


# ---------------------------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------------------------


class _DrawerAcker(_Acker):
	"""An answer that Backend-Core refused is not a failure of the entry. It leaves the leg, as in the sale legs."""

	answering = False
	ends_the_run = (DrawerCashUnanswered,)

	def _send(self, ack: OutcomeAckRequest, outcome: str, *, commit: bool = False) -> str:
		if commit:
			try:
				self._port.commit()
			except Exception as exc:
				raise DrawerCashUnanswered(f"the commit failed: {type(exc).__name__}: {exc}") from exc
		self.answering = True
		return super()._send(ack, outcome)


def post_drawer_cash_work_item(
	work_item: PostingWorkItem,
	*,
	client: PostingFeedClient,
	store: IdempotencyStore,
	port: DrawerCashPort,
) -> str:
	"""Post one ``drawer_cash`` work item and ack the outcome. Returns the outcome."""
	if work_item.kind != "drawer_cash":
		raise ValueError(f"post_drawer_cash_work_item does not post {work_item.kind!r}")
	key = (work_item.source_system, work_item.external_id)
	acker = _DrawerAcker(
		client,
		work_item,
		port,  # type: ignore[arg-type]
		lambda: [(JOURNAL_ENTRY, d.name, d.docstatus) for d in port.existing_entries(*key)],
	)
	try:
		return _post(work_item, acker, store, port)
	except DrawerCashUnanswered:
		raise
	except DrawerCashTransient as exc:
		if acker.created is not None:
			raise DrawerCashUnanswered(
				f"{acker.created.name} exists, but could not be checked: {exc}"
			) from exc
		# Backend-Core gives up after a few offers and the ack carries no reason, so the reason is logged here.
		port.log_undecided(str(exc))
		return acker.transient()
	except DrawerCashRefused as exc:
		return acker.rejected(_ACK_CATEGORY.get(exc.code, "validation"), f"{exc.code}: {exc.message}")
	except Exception as exc:
		if acker.answering:
			raise
		# Terminal-outcome invariant (as the other legs): an unclassified failure never escapes to abort the page.
		message = f"{type(exc).__name__}: {exc}"
		if acker.created is not None:
			return acker.reconcile(
				acker.created, f"unexpected failure after the document was submitted: {message}"
			)
		# Nothing is in the books and nothing was decided about the fact, so it is never refused for good here.
		port.log_undecided(message)
		return acker.transient()


def _post(work_item: PostingWorkItem, acker: _Acker, store: IdempotencyStore, port: DrawerCashPort) -> str:
	body = work_item.drawer_cash
	assert body is not None  # parse guarantees the kind's own body
	existing = _lookup(work_item, port)
	if existing:
		return _settle(work_item, acker, store, port, existing)
	payload = _plan(work_item, body, port)
	if not port.indexes_ready():
		raise DrawerCashTransient("the unique provenance index is absent")
	if not port.writer_ready():
		raise DrawerCashTransient("the site does not hold the drawer cash write identity")
	try:
		name = port.submit(payload)
	except DrawerCashDuplicateProvenance as exc:
		existing = _lookup(work_item, port)
		if not existing:
			# Another run holds the key, or the duplicate is the entry's own name (a naming series that is behind).
			raise DrawerCashTransient(f"a duplicate without an entry of this key: {exc}") from None
		return _settle(work_item, acker, store, port, existing)
	ref = ErpnextDocumentRef(doctype=JOURNAL_ENTRY, name=name)
	acker.created = ref
	try:
		problem = _ledger_problem(body, port, name, [row["account"] for row in payload["accounts"]])
		if problem:
			raise DrawerCashRefused("ledger_mismatch", problem)
		_log(store, work_item, ref)
	except BaseException:
		# Not committed yet, and a later item's commit would keep it: an entry that is not answered never stays.
		acker.created = None
		_undo(port)
		raise
	return acker.posted(ref)


def _undo(port: DrawerCashPort) -> None:
	try:
		port.undo()
	except Exception as exc:
		raise DrawerCashUnanswered(f"the entry could not be taken back: {type(exc).__name__}: {exc}") from exc


def _lookup(work_item: PostingWorkItem, port: DrawerCashPort) -> list[ExistingEntry]:
	"""The entries that carry this key. While that is unknown the item is never refused."""
	try:
		return port.existing_entries(work_item.source_system, work_item.external_id)
	except DrawerCashTransient, DrawerCashUnanswered:
		raise
	except Exception as exc:
		raise DrawerCashTransient(f"existing entries could not be read: {type(exc).__name__}") from exc


def _plan(work_item: PostingWorkItem, body: DrawerCashPosting, port: DrawerCashPort) -> dict:
	"""The Journal Entry to write, or the reason this fact can't be written."""
	problem = shape_problem(work_item, body)
	if problem:
		raise DrawerCashRefused("invalid_shape", problem)
	day = date.fromisoformat(work_item.business_date)
	company = port.company(day)
	if body.currency_code != company.currency:
		raise DrawerCashRefused(
			"currency_mismatch",
			f"the shift is in {body.currency_code}, the Company posts in {company.currency}",
		)
	precision = port.amount_precision(company.currency)
	if round(Decimal(body.amount), precision) != Decimal(body.amount):
		raise DrawerCashRefused(
			"invalid_amount", f"{body.amount} has more decimals than ERPNext keeps ({precision})"
		)
	if company.cash_account is None:
		raise DrawerCashRefused(
			"unmapped_account",
			"no Cash account: map the tender 'cash' to a Mode of Payment that has an account for the Company",
		)
	counter = _counter_account(body, port, company, day)
	return build_entry(work_item, body, company=company, cash_account=company.cash_account, counter=counter)


def _counter_account(
	body: DrawerCashPosting, port: DrawerCashPort, company: DrawerCompany, day: date
) -> DrawerAccount:
	key = map_key(body.fact, body.reason_code)
	try:
		row = parse_drawer_cash_map(port.map_rows()).get(key)
	except DrawerCashMapError as exc:
		raise DrawerCashRefused("unmapped_account", str(exc)) from exc
	if row is None:
		raise DrawerCashRefused("unmapped_account", f"no account is set for {key!r} in Connector Settings")
	problem = account_problem(row, port.account_facts(row, company.name, day), company)
	if problem:
		raise DrawerCashRefused("unmapped_account", problem)
	return row


def _settle(
	work_item: PostingWorkItem,
	acker: _Acker,
	store: IdempotencyStore,
	port: DrawerCashPort,
	docs: list[ExistingEntry],
) -> str:
	"""Ack an entry ERPNext already has. It is never refused, whatever became of the settings since."""
	body = work_item.drawer_cash
	assert body is not None
	submitted = [d for d in docs if d.docstatus == 1]
	doc = (submitted or docs)[0]
	if len(docs) == 1 and doc.docstatus == 0 and doc.in_flight:
		raise DrawerCashTransient(f"{doc.name} is being posted")
	ref = ErpnextDocumentRef(doctype=JOURNAL_ENTRY, name=doc.name)
	acker.created = ref  # it exists: any failure from here reconciles it
	problem = _state_problem(doc, len(docs), len(submitted))
	problem = problem or shape_problem(work_item, body) or entry_mismatch(doc, work_item.business_date, body)
	if problem:
		return acker.reconcile(ref, problem)
	problem = _ledger_problem(body, port, doc.name, [row.account for row in doc.rows])
	if problem:
		return acker.reconcile(ref, f"verification failed: {problem}")
	_log(store, work_item, ref)
	return acker.posted(ref)


def _state_problem(doc: ExistingEntry, found: int, submitted: int) -> str | None:
	if submitted > 1 or (not submitted and found > 1):
		return f"{found} entries carry this key"
	if doc.docstatus == 2:
		return f"{doc.name} is cancelled; the outcome is unknown, never re-posted"
	if doc.docstatus == 0:
		reason = f": {doc.failure}" if doc.failure else ""
		return f"{doc.name} is a Draft that is not in flight and did not submit{reason}"
	return None


def _ledger_problem(
	body: DrawerCashPosting, port: DrawerCashPort, name: str, accounts: list[str]
) -> str | None:
	"""None only when the ledger shows exactly this entry's two rows."""
	change = cash_change(body)
	effect = port.ledger_effect(name)
	if effect == dict(zip(accounts, (change, -change), strict=True)):
		return None
	shown = ", ".join(f"{account} {net}" for account, net in sorted(effect.items())) or "nothing"
	return f"the ledger shows {shown}; Cash must change by {change}"


def _log(store: IdempotencyStore, work_item: PostingWorkItem, ref: ErpnextDocumentRef) -> None:
	try:
		_record(store, work_item, ref)
	except Exception as exc:
		raise DrawerCashUnanswered(f"the posting log failed: {type(exc).__name__}: {exc}") from exc
