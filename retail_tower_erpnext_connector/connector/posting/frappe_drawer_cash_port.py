# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""Frappe-backed :class:`~.drawer_cash_flow.DrawerCashPort` (RTV-111).

The leg's only way to ``frappe`` (its reads of the settings are in ``drawer_cash_settings``, its user in
``drawer_cash_writer``). A thin adapter: every decision lives in the pure
``drawer_cash_flow`` and ``drawer_cash_map``. It writes one native ERPNext Journal Entry through the ORM, as the
``RT Drawer Cash Writer`` service user, so ERPNext's own permission checks apply; it never passes
``ignore_permissions``, never writes the ledger and never edits or cancels a document. Reads go through ``frappe.db``.

Proven by the bench test ``test_drawer_cash_db``.
"""

from __future__ import annotations

import functools
from datetime import date
from decimal import Decimal

import frappe

from .. import drawer_cash_settings
from ..drawer_cash_map import DrawerAccount, DrawerAccountFacts, DrawerCompany
from ..drawer_cash_writer import as_drawer_cash_writer
from ..drawer_cash_writer import writer_ready as _writer_ready
from ..schema import index_present
from .drawer_cash_flow import (
	JOURNAL_ENTRY,
	DrawerCashDuplicateProvenance,
	DrawerCashRefused,
	DrawerCashTransient,
	DrawerCashUnanswered,
	EntryRow,
	ExistingEntry,
)
from .frappe_exceptions import _dup_provenance_exceptions, _transient_exceptions
from .frappe_refusals import failure_comment, refusal_code
from .index_guard import DRAWER_CASH_INDEXES

_SAVEPOINT = "rt_drawer_cash_submit"
# MariaDB: server shutdown, connection killed, server has gone away, lost connection.
_CONNECTION_GONE = ((1053,), (1927,), (2006,), (2013,))
# Validation errors by type, but about the site or the request, not about the document.
_SITE_STATES = (
	"DocumentLockedError",
	"InReadOnlyMode",
	"QueueOverloaded",
	"RateLimitExceededError",
	"DoesNotExistError",
	"AppNotInstalledError",
	"ImplicitCommitError",
	"SessionBootFailed",
)

__all__ = ["FrappeDrawerCashPort"]


def _dec(value) -> Decimal:
	return Decimal(str(value or 0))


def _refuses_the_fact(exc: BaseException) -> bool:
	"""True only for ERPNext's own refusal of the document. Everything else (a lost connection, a lock, a server that is
	read-only or out of time, a missing right) says nothing about the fact, so it must not refuse it for good."""
	from erpnext.utilities.naming import NamingSeriesNotSetError

	states = tuple(getattr(frappe, name) for name in _SITE_STATES)
	return isinstance(exc, frappe.ValidationError) and not isinstance(
		exc, (*_transient_exceptions(), *states, NamingSeriesNotSetError)
	)


def _connection_lost(exc: BaseException) -> bool:
	"""Frappe opens no new connection in a job, so no later item could do better."""
	if isinstance(exc, frappe.db.InterfaceError):
		return True
	return isinstance(exc, frappe.db.OperationalError) and exc.args[:1] in _CONNECTION_GONE


def _undecided(exc: BaseException) -> DrawerCashTransient | DrawerCashUnanswered:
	kind = DrawerCashUnanswered if _connection_lost(exc) else DrawerCashTransient
	return kind(f"{type(exc).__name__}: {exc}")


def _undecided_as_transient(method):
	"""Only ``submit`` gives ERPNext a document to refuse, and it types that itself. Any other failure, also one of
	Frappe's validation errors from a read, is the site's and raises ``DrawerCashTransient``, or ``DrawerCashUnanswered`` when the connection is lost."""

	@functools.wraps(method)
	def wrapper(self, *args, **kwargs):
		try:
			return method(self, *args, **kwargs)
		except DrawerCashTransient, DrawerCashUnanswered, DrawerCashRefused, DrawerCashDuplicateProvenance:
			raise
		except Exception as exc:
			raise _undecided(exc) from exc

	return wrapper


class FrappeDrawerCashPort:
	"""``DrawerCashPort`` over the live site. ``cash_mode`` is the Mode of Payment mapped to the tender ``cash``."""

	def __init__(self, cash_mode: str | None) -> None:
		self._cash_mode = cash_mode

	@_undecided_as_transient
	def indexes_ready(self) -> bool:
		return all(index_present(dt, name, cols) for dt, name, cols in DRAWER_CASH_INDEXES)

	@_undecided_as_transient
	def writer_ready(self) -> bool:
		if _writer_ready():
			return True
		frappe.logger("retail_tower.posting").error(
			"the drawer cash write identity or its Journal Entry rights are missing: run the provisioner"
		)
		return False

	@_undecided_as_transient
	def company(self, day: date) -> DrawerCompany:
		company = drawer_cash_settings.read_company(self._cash_mode, day)
		if company is None:
			raise frappe.DoesNotExistError("the site has no default Company")
		return company

	@_undecided_as_transient
	def amount_precision(self, currency: str) -> int:
		from frappe.model.meta import get_field_precision

		field = frappe.get_meta("Journal Entry Account").get_field("debit_in_account_currency")
		return int(get_field_precision(field, currency=currency))

	@_undecided_as_transient
	def map_rows(self) -> list[dict]:
		return drawer_cash_settings.map_rows()

	@_undecided_as_transient
	def account_facts(self, row: DrawerAccount, company: str, day: date) -> DrawerAccountFacts | None:
		return drawer_cash_settings.account_facts(row, company, day)

	@_undecided_as_transient
	def existing_entries(self, source_system: str, external_id: str) -> list[ExistingEntry]:
		heads = frappe.get_all(
			JOURNAL_ENTRY,
			filters={"rt_source_system": source_system, "rt_external_id": external_id},
			fields=["name", "docstatus", "posting_date"],
			order_by="creation asc",
		)
		return [self._existing(head) for head in heads]

	def _existing(self, head: dict) -> ExistingEntry:
		name, draft = head["name"], int(head["docstatus"]) == 0
		rows = frappe.get_all(
			"Journal Entry Account",
			filters={"parent": name, "parenttype": JOURNAL_ENTRY},
			fields=[
				"account",
				"account_currency",
				"debit_in_account_currency",
				"credit_in_account_currency",
			],
			order_by="idx asc",
		)
		return ExistingEntry(
			name=name,
			docstatus=int(head["docstatus"]),
			posting_date=str(head["posting_date"]),
			rows=tuple(
				EntryRow(
					r["account"],
					r["account_currency"] or "",
					_dec(r["debit_in_account_currency"]) - _dec(r["credit_in_account_currency"]),
				)
				for r in rows
			),
			in_flight=draft and bool(frappe.get_doc(JOURNAL_ENTRY, name).is_locked),
			failure=failure_comment(JOURNAL_ENTRY, name) if draft else None,
		)

	@_undecided_as_transient
	def ledger_effect(self, name: str) -> dict[str, Decimal]:
		"""Debit less credit of the entry's live ledger rows, by account."""
		effect: dict[str, Decimal] = {}
		for row in frappe.get_all(
			"GL Entry",
			filters={"voucher_type": JOURNAL_ENTRY, "voucher_no": name, "is_cancelled": 0},
			fields=["account", "debit", "credit"],
		):
			effect[row["account"]] = (
				effect.get(row["account"], Decimal(0)) + _dec(row["debit"]) - _dec(row["credit"])
			)
		return effect

	@_undecided_as_transient
	def submit(self, payload: dict) -> str:
		"""Insert and submit the entry as a unit; any failure rolls it back."""
		frappe.db.savepoint(_SAVEPOINT)
		try:
			with as_drawer_cash_writer():
				doc = frappe.get_doc(payload)
				doc.insert()
				doc.submit()
			return doc.name
		except BaseException as exc:
			self._rollback()
			raise self._typed(exc) from exc

	def undo(self) -> None:
		"""Take back the entry that ``submit`` just made."""
		self._rollback()

	def _rollback(self) -> None:
		try:
			frappe.db.rollback(save_point=_SAVEPOINT)
		except Exception:
			try:
				frappe.db.rollback()  # a deadlock victim loses the savepoint with its transaction
			except Exception as exc:  # the connection is gone, and the transaction with it
				raise DrawerCashUnanswered(f"{type(exc).__name__}: {exc}") from exc

	def _typed(self, exc: BaseException) -> BaseException:
		if not isinstance(exc, Exception):
			return exc
		if isinstance(exc, _dup_provenance_exceptions()):
			return DrawerCashDuplicateProvenance(f"{type(exc).__name__}: {exc}")
		if not _refuses_the_fact(exc):
			return _undecided(exc)
		code = refusal_code(exc) or "erpnext_refused"
		return DrawerCashRefused(code, f"{type(exc).__name__}: {exc}")

	@_undecided_as_transient
	def commit(self) -> None:
		frappe.db.commit()

	def log_undecided(self, message: str) -> None:
		frappe.logger("retail_tower.posting").error("drawer cash fact not decided: %s", message)
