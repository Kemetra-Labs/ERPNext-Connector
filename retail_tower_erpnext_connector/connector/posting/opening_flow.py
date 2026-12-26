# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""The opening balance legs (RT-1703, W10 RT-1684 slice I-b; posting feed 1.21.0-draft): ERPNext's own opening
tools, exactly once, verified, never faked. Approved for LAB AND SYNTHETIC TENANTS ONLY (RT-1684 comment 19798).

Pure orchestration over an injected :class:`OpeningErpPort` (the Frappe-backed adapter is ``frappe_opening_port``;
nothing here imports frappe, so every branch is unit-tested locally). Retail Tower never constructs a GL entry:
ERPNext's documents do (plan Confluence page 105742337).

``opening_stock`` (one warehouse part of a batch):

  - ONE submitted Stock Reconciliation with purpose "Opening Stock" into the part's warehouse, difference account
    the Company's Temporary Opening account, each row at the merchant's declared quantity and valuation rate. Its
    Stock Ledger then holds the first FIFO layer, which a later sale's COGS is taken from and which a later count-up
    finds as valuation history;
  - posted at the start of the cutover date (``businessDate`` 00:00:00), before any sale of that day;
  - an opening is the FIRST movement of its Item at its warehouse: an Item with stock history there is refused
    (``opening_stock_not_first``), never silently re-valued;
  - Backend-Core adds up line values rounded half to even to two decimals (RTV-90), and the ledger must end at zero: a
    site that rounds a line's value otherwise, or keeps fewer decimals of its quantity, is refused
    (``stock_value_rounding``, ``quantity_precision``);
  - one bad line, Item, unit or warehouse refuses the WHOLE part before anything is written;
  - after the write each row's ``qty_after_transaction`` and valuation rate must equal the intent.

Both legs, when the part says ``requireEmptyBooks`` (RTV-92, a business with a books start date): before a run writes
anything (for the ledger, before its missing parties), the Company must have no live entry of a document that is not an opening of Retail
Tower, else ``books_not_empty`` names one and nothing is written. A check that fails or takes too long is "try later".
A part whose documents all exist is not checked, so a lost answer never blocks an opening that is in.

``opening_ledger`` (the rest of the batch, after every stock part):

  - each receivable an opening Sales Invoice and each payable an opening Purchase Invoice, built as ERPNext's Opening
    Invoice Creation Tool builds them (``is_opening = Yes``, one row on the Temporary Opening account, the original
    invoice date and due date kept for ageing), then ONE Journal Entry (``Opening Entry``, ``is_opening = Yes``)
    for the residual balances, balanced by one Temporary Opening row;
  - RTV-127: a payable that is what is left of a Retail Tower invoice also carries
    ``rt_invoice_external_id = supplier_invoice:<ref>``, by which payments and balance readings find it; the value
    received and not billed before the books start is one more Journal Entry row, a credit on the Company's "stock
    received but not billed" account, which the later invoices clear;
  - a journal line on a receivable, payable or stock account, or on Temporary Opening itself, is refused
    (``control_account_in_journal``): only the invoices and the Stock Reconciliations post those;
  - ZERO CHECK, before anything new is submitted: the live Temporary Opening balance plus the effect of every
    document still to post must be zero, else ``temporary_opening_not_zero`` and nothing is submitted;
  - also before the first document (RTV-90): every posting date is open (``closed_period``) and every Customer and
    Supplier is found or created, all or none, so a name conflict (``party_conflict``) or a blocked party
    (``party_not_allowed``) does not stop the batch in the middle;
  - every document carries its own provenance key, ``opening_ledger:<batchRef>#receivable:<rowRef>``,
    ``#payable:<rowRef>`` or ``#journal``: a re-run finds what exists and creates only what is missing;
  - after the writes Temporary Opening must read back zero, else ``reconciliation_required``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Protocol

from .contracts import (
	ErpnextDocumentRef,
	OpeningInvoiceRow,
	OpeningLedgerPosting,
	OpeningStockPosting,
	PostingWorkItem,
)
from .count_flow import CountDuplicateProvenance, CountRefused, CountTransient
from .idempotency import IdempotencyStore
from .posting_time import format_time
from .purchase_flow import PurchaseItemFacts, item_problem
from .transfer_flow import _Acker, _record
from .uom import UomMap

STOCK_RECONCILIATION = "Stock Reconciliation"
SALES_INVOICE = "Sales Invoice"
PURCHASE_INVOICE = "Purchase Invoice"
JOURNAL_ENTRY = "Journal Entry"
_PARTY_DOCTYPE = {SALES_INVOICE: "Customer", PURCHASE_INVOICE: "Supplier"}
OPENING_PURPOSE = "Opening Stock"
START_OF_DAY = "00:00:00.000000"  # the HH:MM:SS.ffffff form format_time uses
OPENING_ITEM_NAME = "Opening Invoice Item"  # the row name ERPNext's Opening Invoice Creation Tool gives
# RTV-89: ERPNext submits a Stock Reconciliation or a Journal Entry of more rows in a background job, so it could not
# be checked here. Backend-Core cuts and checks to the same number.
MAX_ROWS = 100
LINE_VALUE_UNIT = Decimal("0.01")  # Backend-Core rounds each stock line's value to it, half to even
CONTROL_ACCOUNT_TYPES = frozenset({"Receivable", "Payable", "Stock"})

OpeningTransient = CountTransient
OpeningRefused = CountRefused
OpeningDuplicateProvenance = CountDuplicateProvenance

# Refusal code -> the existing RejectionReason.category it is reported as; every other code is `validation`.
ACK_CATEGORY = {
	"closed_period": "closed_period",
	"unmapped_item": "unmapped_item",
	"unmapped_account": "unmapped_account",
	"back_dated_permission": "other",
	"provenance_conflict": "other",
}


@dataclass(frozen=True)
class AccountFacts:
	"""What the site says about one Account of the Company."""

	exists: bool
	is_group: bool = False
	account_type: str = ""
	disabled: bool = False
	profit_and_loss: bool = False
	frozen: bool = False


@dataclass(frozen=True)
class ExistingOpening:
	"""One opening document found by provenance (Draft, submitted or cancelled).

	``signature`` is the comparable content of the document: for a Stock Reconciliation its rows
	``(item, warehouse, qty, rate)``; for an invoice ``(party, posting date, due date, amount)``; for a Journal
	Entry its rows ``(account, debit, credit)``. The port and the builders below produce the same shape."""

	name: str
	docstatus: int
	posting_date: str
	posting_time: str = START_OF_DAY
	signature: tuple = ()
	in_flight: bool = False
	failure: str | None = None


@dataclass(frozen=True)
class StockRowReadBack:
	"""One Stock Ledger Entry of a posted opening: Item, Warehouse, quantity after it and its valuation rate."""

	item_code: str
	warehouse: str
	qty_after: str
	valuation_rate: str


class OpeningErpPort(Protocol):
	"""Everything the legs need from the site. Transient failures raise :class:`OpeningTransient`."""

	def indexes_ready(self) -> bool: ...

	def writer_ready(self) -> bool: ...

	def company(self) -> str: ...

	def company_currency(self, company: str) -> str: ...

	def amount_precision(self, currency: str) -> int: ...

	def rate_precision(self, currency: str) -> int: ...

	def quantity_precision(self) -> int: ...

	def line_values(self, lines: list[tuple[str, str]]) -> list[Decimal]:
		"""The value ERPNext will post for each ``(quantity, rate)``, rounded as the site rounds."""
		...

	def item_facts(self, item_codes: list[str]) -> dict[str, PurchaseItemFacts]: ...

	def warehouse_problem(self, warehouse: str, company: str) -> str | None: ...

	def foreign_entry(self, company: str, source_system: str) -> str | None:
		"""A document with a live entry in the Company that carries no opening reference of ``source_system``, as
		"type number"; ``None`` when there is none. Any failure to answer is :class:`OpeningTransient`."""
		...

	def stock_history(self, item_codes: list[str], warehouse: str) -> set[str]: ...

	def temporary_opening_account(self, company: str) -> str | None: ...

	def unbilled_receipts_account(self, company: str) -> str | None:
		"""The Company's "stock received but not billed" account (RTV-127)."""
		...

	def invoice_key_ready(self) -> bool:
		"""Whether the Purchase Invoice has ``rt_invoice_external_id``; without it ERPNext would drop the key."""
		...

	def cost_center(self, company: str) -> str | None: ...

	def account_facts(self, accounts: list[str], company: str) -> dict[str, AccountFacts]: ...

	def check_posting_date(self, doctype: str, company: str, posting_date: str) -> None:
		"""Raises the refusal ERPNext would give for a document of that day."""
		...

	def check_bill_numbers(self, company: str, bills: list[tuple[str, str, str]]) -> None:
		"""Refuses two ``(supplier, bill number, date)`` that ERPNext would take for the same bill, when it checks."""
		...

	def ensure_parties(self, company: str, parties: list[tuple[str, str, str]]) -> list[str]:
		"""The mirror of each ``(Customer or Supplier, party ref, name)``, found or created. All or none is created.
		A name that is taken and a party ERPNext would not post to are refused."""
		...

	def undo_parties(self) -> None:
		"""Takes back what ``ensure_parties`` created, while no document of the ledger exists."""
		...

	def existing_documents(
		self, doctype: str, source_system: str, external_id: str
	) -> list[ExistingOpening]: ...

	def balance(self, company: str, account: str) -> Decimal: ...

	def effect(self, doctype: str, name: str, account: str) -> Decimal: ...

	def submit(self, payload: dict) -> str: ...

	def read_back_stock(self, name: str) -> list[StockRowReadBack]: ...

	def commit(self) -> None: ...


def _refuse(code: str, message: str) -> OpeningRefused:
	return OpeningRefused(code, message)


def _decimals(value: str) -> int:
	exponent = Decimal(value).normalize().as_tuple().exponent
	return max(0, -exponent) if isinstance(exponent, int) else 0


# ---------------------------------------------------------------------------------------------
# Existing-document decision (shared by both legs)
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Decision:
	"""What a provenance lookup means: ``proceed``, ``echo``, ``in_flight`` or ``reconcile``."""

	action: str
	document: ExistingOpening | None = None
	message: str = ""


def classify_existing(docs: list[ExistingOpening], signature: tuple, stamp: tuple[str, str]) -> Decision:
	"""Draft-aware, fail-closed: only an empty lookup lets a new document be created."""
	if not docs:
		return Decision("proceed")
	submitted = [d for d in docs if d.docstatus == 1]
	if len(submitted) > 1:
		return Decision("reconcile", submitted[0], f"{len(submitted)} submitted documents carry this key")
	if submitted:
		doc = submitted[0]
		if (doc.posting_date, format_time(doc.posting_time)) != stamp:
			return Decision("reconcile", doc, f"{doc.name} is stamped {doc.posting_date} {doc.posting_time}")
		if tuple(sorted(doc.signature)) != tuple(sorted(signature)):
			return Decision("reconcile", doc, f"{doc.name} differs from the intent")
		return Decision("echo", doc)
	if len(docs) > 1:
		return Decision("reconcile", docs[0], f"{len(docs)} documents carry this key")
	doc = docs[0]
	if doc.docstatus == 2:
		return Decision("reconcile", doc, f"{doc.name} is cancelled; the outcome is unknown, never re-posted")
	if doc.in_flight:
		return Decision("in_flight", doc)
	reason = f": {doc.failure}" if doc.failure else ""
	return Decision(
		"reconcile", doc, f"{doc.name} is a Draft that is not in flight and did not submit{reason}"
	)


# ---------------------------------------------------------------------------------------------
# opening_stock: pure rules
# ---------------------------------------------------------------------------------------------


def stock_shape_problem(work_item: PostingWorkItem, body: OpeningStockPosting) -> str | None:
	"""The rules JSON Schema cannot express (RT-1701 note), or ``None``."""
	expected = f"opening_stock:{body.part_ref}"
	if work_item.external_id.lower() != expected.lower():
		return f"externalId {work_item.external_id!r} is not the provenance key {expected!r}"
	if body.part_index > body.part_count:
		return f"partIndex {body.part_index} is above partCount {body.part_count}"
	if len({line.line_ref for line in body.lines}) != len(body.lines):
		return "lineRef is not unique within the part"
	if len({line.item_code for line in body.lines}) != len(body.lines):
		return "the same Item appears twice in one part"
	return None


def stock_signature(body: OpeningStockPosting) -> tuple:
	return tuple(
		(line.item_code, body.warehouse, Decimal(line.quantity), Decimal(line.valuation_rate))
		for line in body.lines
	)


def build_opening_stock(
	body: OpeningStockPosting,
	*,
	company: str,
	business_date: str,
	difference_account: str,
	source_system: str,
	external_id: str,
) -> dict:
	"""The Stock Reconciliation (Opening Stock) payload: one row per line, at the declared valuation rate."""
	return {
		"doctype": STOCK_RECONCILIATION,
		"purpose": OPENING_PURPOSE,
		"company": company,
		"set_posting_time": 1,
		"posting_date": business_date,
		"posting_time": START_OF_DAY,
		"expense_account": difference_account,
		"rt_source_system": source_system,
		"rt_external_id": external_id,
		"items": [
			{
				"item_code": line.item_code,
				"warehouse": body.warehouse,
				"qty": line.quantity,
				"valuation_rate": line.valuation_rate,
				# A zero rate is a line the merchant confirmed as free or written off (Console zeroCostConfirmed).
				"allow_zero_valuation_rate": int(Decimal(line.valuation_rate) == 0),
			}
			for line in body.lines
		],
	}


def stock_verification_problem(body: OpeningStockPosting, ledger: list[StockRowReadBack]) -> str | None:
	"""Each row's ledger entry leaves exactly the declared quantity at exactly the declared rate."""
	by_key = {(e.item_code, e.warehouse): e for e in ledger}
	if len(by_key) != len(ledger):
		return "more than one Stock Ledger Entry per Item and warehouse"
	for line in body.lines:
		entry = by_key.pop((line.item_code, body.warehouse), None)
		if entry is None:
			return f"no Stock Ledger Entry read back for {line.item_code} at {body.warehouse}"
		if Decimal(entry.qty_after) != Decimal(line.quantity):
			return f"{line.item_code}: quantity after is {entry.qty_after}, expected {line.quantity}"
		if Decimal(entry.valuation_rate) != Decimal(line.valuation_rate):
			return (
				f"{line.item_code}: valuation rate is {entry.valuation_rate}, expected {line.valuation_rate}"
			)
	if by_key:
		return f"unexpected Stock Ledger Entries for {sorted(by_key)}"
	return None


# ---------------------------------------------------------------------------------------------
# opening_ledger: pure rules
# ---------------------------------------------------------------------------------------------


def ledger_shape_problem(work_item: PostingWorkItem, body: OpeningLedgerPosting) -> str | None:
	expected = f"opening_ledger:{body.batch_ref}"
	if work_item.external_id.lower() != expected.lower():
		return f"externalId {work_item.external_id!r} is not the provenance key {expected!r}"
	refs = [r.row_ref for r in (*body.receivables, *body.payables)] + [j.line_ref for j in body.journal_lines]
	if len(set(refs)) != len(refs):
		return "rowRef / lineRef is not unique within the batch"
	for row in (*body.receivables, *body.payables):
		if row.posting_date > work_item.business_date:
			return f"open invoice {row.legacy_invoice_number!r} is dated after the cutover date"
		if row.due_date < row.posting_date:
			return f"open invoice {row.legacy_invoice_number!r} is due before it was issued"
	return None


@dataclass
class PlannedDocument:
	"""One document of the ledger leg: its key, the comparable signature, its Temporary Opening effect
	(debit minus credit) and how to build it once the party is known."""

	doctype: str
	external_id: str
	stamp: tuple[str, str]
	signature: tuple
	effect: Decimal
	row: OpeningInvoiceRow | None = None
	party: str | None = None
	decision: Decision = field(default_factory=lambda: Decision("proceed"))
	created: ErpnextDocumentRef | None = None

	@property
	def ref(self) -> ErpnextDocumentRef | None:
		"""The document of this key: created by this run, or found by the provenance lookup."""
		if self.created is not None:
			return self.created
		found = self.decision.document
		return None if found is None else ErpnextDocumentRef(doctype=self.doctype, name=found.name)


def journal_rows(
	body: OpeningLedgerPosting, temporary_opening: str, unbilled_account: str = ""
) -> list[tuple[str, Decimal, Decimal]]:
	"""The Journal Entry rows: every journal line, the "received, not billed" credit when there is one, then ONE
	Temporary Opening row that balances them (or none)."""
	rows = [(j.account, Decimal(j.debit), Decimal(j.credit)) for j in body.journal_lines]
	if body.received_not_billed is not None:
		rows.append((unbilled_account, Decimal(0), Decimal(body.received_not_billed)))
	net = sum((d - c for _, d, c in rows), Decimal(0))
	if net > 0:
		rows.append((temporary_opening, Decimal(0), net))
	elif net < 0:
		rows.append((temporary_opening, -net, Decimal(0)))
	return rows


def plan_ledger(
	work_item: PostingWorkItem,
	body: OpeningLedgerPosting,
	temporary_opening: str,
	unbilled_account: str = "",
) -> list[PlannedDocument]:
	"""Every document of the batch in posting order: receivables, payables, then the Journal Entry."""
	base = work_item.external_id
	planned: list[PlannedDocument] = []
	for row in body.receivables:
		amount = Decimal(row.outstanding_amount)
		planned.append(
			PlannedDocument(
				SALES_INVOICE,
				f"{base}#receivable:{row.row_ref}",
				(row.posting_date, START_OF_DAY),
				((row.party_ref, row.posting_date, row.due_date, amount),),
				-amount,  # the opening row credits Temporary Opening
				row,
			)
		)
	for row in body.payables:
		amount = Decimal(row.outstanding_amount)
		planned.append(
			PlannedDocument(
				PURCHASE_INVOICE,
				f"{base}#payable:{row.row_ref}",
				(row.posting_date, START_OF_DAY),
				((row.party_ref, row.posting_date, row.due_date, amount),),
				amount,  # the opening row debits Temporary Opening
				row,
			)
		)
	rows = journal_rows(body, temporary_opening, unbilled_account)
	if rows:
		effect = sum((d - c for account, d, c in rows if account == temporary_opening), Decimal(0))
		planned.append(
			PlannedDocument(
				JOURNAL_ENTRY,
				f"{base}#journal",
				(work_item.business_date, START_OF_DAY),
				tuple(rows),
				effect,
			)
		)
	return planned


def document_keys(work_item: PostingWorkItem) -> list[tuple[str, str]]:
	"""(DocType, provenance key) of every document this opening work item posts."""
	body = work_item.opening_ledger
	if body is None:
		return [(STOCK_RECONCILIATION, work_item.external_id)]
	# The keys do not depend on the Temporary Opening account.
	return [(doc.doctype, doc.external_id) for doc in plan_ledger(work_item, body, "")]


def journal_account_problem(
	body: OpeningLedgerPosting, facts: dict[str, AccountFacts], temporary_opening: str
) -> OpeningRefused | None:
	for line in body.journal_lines:
		f = facts.get(line.account)
		if f is None or not f.exists:
			return _refuse(
				"unmapped_account", f"account {line.account!r} does not exist in the Company's chart"
			)
		if f.is_group or f.disabled:
			return _refuse("unmapped_account", f"account {line.account!r} is a group or disabled account")
		if (
			line.account == temporary_opening
			or f.account_type in CONTROL_ACCOUNT_TYPES
			or f.account_type == "Temporary"
		):
			return _refuse(
				"control_account_in_journal",
				f"account {line.account!r} ({f.account_type or 'Temporary Opening'}) is posted only by the opening "
				"invoices and the Stock Reconciliations",
			)
		if f.profit_and_loss or f.frozen:
			why = "an income or expense account" if f.profit_and_loss else "frozen"
			return _refuse(
				"account_not_allowed",
				f"account {line.account!r} is {why}; ERPNext refuses it in an Opening Entry",
			)
	return None


def build_opening_invoice(
	planned: PlannedDocument,
	*,
	company: str,
	currency: str,
	temporary_opening: str,
	cost_center: str | None,
	source_system: str,
) -> dict:
	"""An opening Sales or Purchase Invoice, shaped as the Opening Invoice Creation Tool shapes one."""
	row = planned.row
	assert row is not None and planned.party is not None
	sales = planned.doctype == SALES_INVOICE
	item = {
		"item_name": OPENING_ITEM_NAME,
		"description": f"{OPENING_ITEM_NAME} {row.legacy_invoice_number}",
		"qty": 1,
		"conversion_factor": 1,
		"rate": row.outstanding_amount,
		"cost_center": cost_center,
		("income_account" if sales else "expense_account"): temporary_opening,
	}
	payload = {
		"doctype": planned.doctype,
		"company": company,
		"is_opening": "Yes",
		"set_posting_time": 1,
		"posting_date": row.posting_date,
		"posting_time": START_OF_DAY,
		"due_date": row.due_date,
		"currency": currency,
		"conversion_rate": 1,
		"update_stock": 0,
		"disable_rounded_total": 1,
		"ignore_pricing_rule": 1,
		"taxes_and_charges": "",
		"taxes": [],
		"remarks": f"Opening balance: invoice {row.legacy_invoice_number} of the previous books",
		"rt_source_system": source_system,
		"rt_external_id": planned.external_id,
		"items": [item],
	}
	if not sales and row.purchase_invoice_ref is not None:
		payload["rt_invoice_external_id"] = f"supplier_invoice:{row.purchase_invoice_ref}"
	if sales:
		payload["customer"] = planned.party
		payload["is_pos"] = 0
	else:
		payload["supplier"] = planned.party
		payload["bill_no"] = row.legacy_invoice_number
		payload["bill_date"] = row.posting_date
	return payload


def build_opening_journal(
	planned: PlannedDocument, *, company: str, cost_center: str | None, source_system: str, accountant: str
) -> dict:
	return {
		"doctype": JOURNAL_ENTRY,
		"voucher_type": "Opening Entry",
		"is_opening": "Yes",
		"company": company,
		"posting_date": planned.stamp[0],
		"multi_currency": 0,
		# As in drawer_cash_flow: `remark` is on the form and in the ledger, the flag keeps ERPNext from rewriting it.
		"custom_remark": 1,
		"remark": f"Opening balances signed by {accountant}",
		"rt_source_system": source_system,
		"rt_external_id": planned.external_id,
		"accounts": [
			{
				"account": account,
				"debit_in_account_currency": str(debit),
				"credit_in_account_currency": str(credit),
				"cost_center": cost_center,
			}
			for account, debit, credit in planned.signature
		],
	}


def amounts_problem(body: OpeningLedgerPosting, precision: int) -> str | None:
	values = [r.outstanding_amount for r in (*body.receivables, *body.payables)]
	values += [v for j in body.journal_lines for v in (j.debit, j.credit)]
	values += [] if body.received_not_billed is None else [body.received_not_billed]
	for value in values:
		if _decimals(value) > precision:
			return f"amount {value} has more than the {precision} decimal places the Company currency keeps"
	return None


# ---------------------------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------------------------


def _check_books_are_empty(port: OpeningErpPort, company: str, source_system: str) -> None:
	entry = port.foreign_entry(company, source_system)
	if entry is not None:
		raise _refuse(
			"books_not_empty", f"{entry} is in the books already; cancel it, then offer the opening again"
		)


def _check_stock_part(body: OpeningStockPosting, port: OpeningErpPort, company: str, uom_map: UomMap) -> str:
	"""Refuse (fail closed) a part the site cannot post as sent. Returns the Temporary Opening account."""
	if len(body.lines) > MAX_ROWS:
		raise _too_many_rows("the part", len(body.lines))
	currency = port.company_currency(company)
	if body.currency_code != currency:
		raise _refuse(
			"currency_mismatch", f"the part is in {body.currency_code}, the Company posts in {currency}"
		)
	facts = port.item_facts(sorted({line.item_code for line in body.lines}))
	precision = port.rate_precision(currency)
	for line in body.lines:
		item_problem(line.item_code, facts.get(line.item_code), line.unit, uom_map)
		if _decimals(line.valuation_rate) > precision:
			raise _refuse(
				"cost_precision",
				f"valuationRate {line.valuation_rate} of {line.item_code!r} has more than the {precision} decimal "
				"places the site keeps for a rate",
			)
	_check_line_values(body, port)
	problem = port.warehouse_problem(body.warehouse, company)
	if problem:
		raise _refuse("unmapped_bucket", f"warehouse {body.warehouse!r}: {problem}")
	moved = port.stock_history(sorted(facts), body.warehouse)
	if moved:
		raise _refuse(
			"opening_stock_not_first",
			f"{sorted(moved)} already have stock movements at {body.warehouse!r}; an opening is the first movement",
		)
	return _temporary_opening(port, company)


def _check_line_values(body: OpeningStockPosting, port: OpeningErpPort) -> None:
	"""The stock posts long before the ledger, so a line the site would value otherwise is refused here."""
	precision = port.quantity_precision()
	values = port.line_values([(line.quantity, line.valuation_rate) for line in body.lines])
	for line, value in zip(body.lines, values, strict=True):
		if _decimals(line.quantity) > precision:
			raise _refuse(
				"quantity_precision",
				f"quantity {line.quantity} of {line.item_code!r} has more than the {precision} decimal places the "
				"site keeps for a quantity",
			)
		exact = Decimal(line.quantity) * Decimal(line.valuation_rate)
		expected = exact.quantize(LINE_VALUE_UNIT, ROUND_HALF_EVEN)
		if value != expected:
			raise _refuse(
				"stock_value_rounding",
				f"ERPNext would value {line.item_code!r} at {value}, Retail Tower at {expected}: the site's currency "
				"precision or rounding method differs",
			)


def _too_many_rows(what: str, rows: int) -> OpeningRefused:
	return _refuse("too_many_rows", f"{what} has {rows} rows; ERPNext posts at most {MAX_ROWS} at once")


def _temporary_opening(port: OpeningErpPort, company: str) -> str:
	account = port.temporary_opening_account(company)
	if not account:
		raise _refuse("unmapped_account", f"Company {company!r} has no Temporary Opening account")
	return account


def post_opening_stock(
	work_item: PostingWorkItem,
	acker: _Acker,
	store: IdempotencyStore,
	port: OpeningErpPort,
	uom_map: UomMap,
) -> str:
	body = work_item.opening_stock
	assert body is not None  # parse guarantees the kind's own body
	problem = stock_shape_problem(work_item, body)
	if problem:
		raise _refuse("invalid_shape", problem)
	if not port.indexes_ready() or not port.writer_ready():
		# The unique provenance indexes or the opening write identity are absent: pause, never post unguarded.
		return acker.transient()
	stamp = (work_item.business_date, START_OF_DAY)
	signature = stock_signature(body)
	key = (STOCK_RECONCILIATION, work_item.source_system, work_item.external_id)
	decision = classify_existing(port.existing_documents(*key), signature, stamp)
	if decision.action != "proceed":
		return _existing_stock(work_item, acker, store, port, decision, body)
	company = port.company()
	if body.require_empty_books:
		_check_books_are_empty(port, company, work_item.source_system)
	temporary_opening = _check_stock_part(body, port, company, uom_map)
	payload = build_opening_stock(
		body,
		company=company,
		business_date=work_item.business_date,
		difference_account=temporary_opening,
		source_system=work_item.source_system,
		external_id=work_item.external_id,
	)
	try:
		name = port.submit(payload)
	except OpeningDuplicateProvenance:
		# A race or a crash window: a document with this key exists now. Re-classify, never resubmit.
		decision = classify_existing(port.existing_documents(*key), signature, stamp)
		if decision.action == "proceed":
			return acker.transient()
		return _existing_stock(work_item, acker, store, port, decision, body)
	return _verify_stock(work_item, acker, store, port, body, name, "")


def _verify_stock(
	work_item: PostingWorkItem,
	acker: _Acker,
	store: IdempotencyStore,
	port: OpeningErpPort,
	body: OpeningStockPosting,
	name: str,
	where: str,
) -> str:
	ref = ErpnextDocumentRef(doctype=STOCK_RECONCILIATION, name=name)
	acker.created = ref  # it exists: an unexpected read-back failure reconciles it, never rejects as unposted
	problem = stock_verification_problem(body, port.read_back_stock(name))
	if problem:
		return acker.reconcile(ref, f"verification failed{where}: {problem}")
	_record(store, work_item, ref)
	return acker.posted(ref)


def _existing_stock(
	work_item: PostingWorkItem,
	acker: _Acker,
	store: IdempotencyStore,
	port: OpeningErpPort,
	decision: Decision,
	body: OpeningStockPosting,
) -> str:
	doc = decision.document
	assert doc is not None
	if decision.action == "in_flight":
		return acker.transient()  # never resubmit a Draft someone is already submitting
	if decision.action == "reconcile":
		return acker.reconcile(
			ErpnextDocumentRef(doctype=STOCK_RECONCILIATION, name=doc.name), decision.message
		)
	return _verify_stock(work_item, acker, store, port, body, doc.name, " on the existing document")


_WAIT = "wait"


def _stock_parts_ready(
	work_item: PostingWorkItem, body: OpeningLedgerPosting, port: OpeningErpPort
) -> ErpnextDocumentRef | str | None:
	"""The first posted part (the ack's ref when the ledger creates nothing), or ``_WAIT`` while a part is not
	posted yet. A cancelled part is refused: it is never re-posted, so the ledger would wait for ever."""
	first: ErpnextDocumentRef | None = None
	for key in body.stock_parts:
		docs = port.existing_documents(STOCK_RECONCILIATION, work_item.source_system, key)
		submitted = [d for d in docs if d.docstatus == 1]
		if not submitted and any(d.docstatus == 2 for d in docs):
			raise _refuse("stock_part_cancelled", f"the Stock Reconciliation of {key} is cancelled")
		if len(submitted) != 1:
			return _WAIT
		first = first or ErpnextDocumentRef(doctype=STOCK_RECONCILIATION, name=submitted[0].name)
	return first


@dataclass(frozen=True)
class _LedgerSite:
	company: str
	currency: str
	temporary_opening: str
	cost_center: str | None
	unbilled_account: str


def _check_ledger(body: OpeningLedgerPosting, port: OpeningErpPort) -> _LedgerSite:
	"""Refuse (fail closed) a batch the site cannot post as sent."""
	company = port.company()
	currency = port.company_currency(company)
	if body.currency_code != currency:
		raise _refuse(
			"currency_mismatch", f"the batch is in {body.currency_code}, the Company posts in {currency}"
		)
	problem = amounts_problem(body, port.amount_precision(currency))
	if problem:
		raise _refuse("cost_precision", problem)
	temporary_opening = _temporary_opening(port, company)
	accounts = sorted({j.account for j in body.journal_lines})
	refusal = journal_account_problem(body, port.account_facts(accounts, company), temporary_opening)
	if refusal:
		raise refusal
	unbilled = _unbilled_account(body, port, company)
	return _LedgerSite(company, currency, temporary_opening, port.cost_center(company), unbilled)


def _unbilled_account(body: OpeningLedgerPosting, port: OpeningErpPort, company: str) -> str:
	"""The account of the "received, not billed" row, or ``""`` when the batch has none (RTV-127)."""
	if body.received_not_billed is None:
		return ""
	account = port.unbilled_receipts_account(company)
	facts = port.account_facts([account], company).get(account) if account else None
	if (
		facts is None
		or not facts.exists
		or facts.is_group
		or facts.disabled
		or facts.frozen
		or facts.profit_and_loss
	):
		raise _refuse(
			"unmapped_account",
			f"Company {company!r} has no usable 'stock received but not billed' account: {account!r}",
		)
	return account


def _zero_check(port: OpeningErpPort, site: _LedgerSite, to_create: list[PlannedDocument]) -> None:
	"""Before anything new is submitted: the live balance plus what is left to post must be zero."""
	if not to_create:
		return
	live = port.balance(site.company, site.temporary_opening)
	remaining = sum((d.effect for d in to_create), Decimal(0))
	if live + remaining != 0:
		raise _refuse(
			"temporary_opening_not_zero",
			f"Temporary Opening would end at {live + remaining} (now {live}, this batch {remaining}); "
			"nothing was submitted",
		)


def _invoice_key_ready(body: OpeningLedgerPosting, port: OpeningErpPort) -> bool:
	"""False while a bill would be written without its Retail Tower invoice key: the site has not migrated (RTV-127)."""
	return not any(r.purchase_invoice_ref for r in body.payables) or port.invoice_key_ready()


def post_opening_ledger(
	work_item: PostingWorkItem,
	acker: _Acker,
	store: IdempotencyStore,
	port: OpeningErpPort,
	uom_map: UomMap,
) -> str:
	del uom_map  # the legs share one signature; the ledger has no units
	body = work_item.opening_ledger
	assert body is not None
	problem = ledger_shape_problem(work_item, body)
	if problem:
		raise _refuse("invalid_shape", problem)
	if not port.indexes_ready() or not port.writer_ready() or not _invoice_key_ready(body, port):
		return acker.transient()
	first_part = _stock_parts_ready(work_item, body, port)
	if first_part == _WAIT:
		return acker.transient()  # a stock part is not posted yet: retried, never a guess
	found = _documents_of_earlier_runs(work_item, body, port, acker)
	site = _check_ledger(body, port)
	planned = plan_ledger(work_item, body, site.temporary_opening, site.unbilled_account)
	for doc in planned:
		doc.decision = classify_existing(found.get(doc.external_id, []), doc.signature, doc.stamp)
		if doc.decision.action in ("reconcile", "in_flight"):
			return _halt(acker, doc)
	to_create = [d for d in planned if d.decision.action == "proceed"]
	_check_before_the_first_document(work_item, body, port, site, to_create)
	for doc in to_create:
		try:
			halted = _create(work_item, doc, port, body, site, acker)
		except Exception:
			if acker.created is None:
				port.undo_parties()
			raise
		if halted is not None:
			return halted
	return _finish(work_item, acker, store, port, site, planned, first_part)  # type: ignore[arg-type]


def _check_before_the_first_document(
	work_item: PostingWorkItem,
	body: OpeningLedgerPosting,
	port: OpeningErpPort,
	site: _LedgerSite,
	to_create: list[PlannedDocument],
) -> None:
	"""A batch that stops halfway needs work by hand, so what ERPNext is known to refuse is refused here: too many
	journal rows, a total that is not zero, a closed day, a repeated bill number, a party it would not post to. The
	journal's accounts were checked before. A site's own rules and custom fields can still stop a later document."""
	if to_create and body.require_empty_books:
		# Before the zero check: a foreign document on Temporary Opening is named, not reported as a wrong total.
		_check_books_are_empty(port, site.company, work_item.source_system)
	for doc in to_create:
		if doc.doctype == JOURNAL_ENTRY and len(doc.signature) > MAX_ROWS:
			raise _too_many_rows("the opening journal", len(doc.signature))
	_zero_check(port, site, to_create)
	for doctype, posting_date in sorted({(d.doctype, d.stamp[0]) for d in to_create}):
		port.check_posting_date(doctype, site.company, posting_date)
	bills = [d.row for d in to_create if d.doctype == PURCHASE_INVOICE and d.row is not None]
	port.check_bill_numbers(
		site.company, [(r.party_ref, r.legacy_invoice_number, r.posting_date) for r in bills]
	)
	_ensure_parties(port, site, to_create)


def _ensure_parties(port: OpeningErpPort, site: _LedgerSite, to_create: list[PlannedDocument]) -> None:
	invoices = [(doc, doc.row) for doc in to_create if doc.row is not None]
	names = port.ensure_parties(
		site.company,
		[(_PARTY_DOCTYPE[doc.doctype], row.party_ref, row.party_name) for doc, row in invoices],
	)
	for (doc, _), name in zip(invoices, names, strict=True):
		doc.party = name


def _documents_of_earlier_runs(
	work_item: PostingWorkItem, body: OpeningLedgerPosting, port: OpeningErpPort, acker: _Acker
) -> dict[str, list[ExistingOpening]]:
	"""The documents that already carry a key of this batch. RTV-89: a run that stopped halfway left some submitted, so
	a refusal from here on is never acked as "nothing posted"."""
	found: dict[str, list[ExistingOpening]] = {}
	for doc in plan_ledger(work_item, body, ""):  # only the keys: they do not depend on the account
		docs = port.existing_documents(doc.doctype, work_item.source_system, doc.external_id)
		found[doc.external_id] = docs
		live = next((d for d in docs if d.docstatus == 1), None)
		if live is not None:
			acker.created = ErpnextDocumentRef(doctype=doc.doctype, name=live.name)
	return found


def _finish(
	work_item: PostingWorkItem,
	acker: _Acker,
	store: IdempotencyStore,
	port: OpeningErpPort,
	site: _LedgerSite,
	planned: list[PlannedDocument],
	first_part: ErpnextDocumentRef | None,
) -> str:
	head = _ack_ref(planned, first_part)
	if head is None:
		raise _refuse("invalid_shape", "the batch posts no document at all")
	final = port.balance(site.company, site.temporary_opening)
	if final != 0:
		return acker.reconcile(head, f"Temporary Opening reads {final} after the batch, expected 0")
	_record(store, work_item, head)
	return acker.posted(head)


def _halt(acker: _Acker, doc: PlannedDocument) -> str:
	found = doc.decision.document
	assert found is not None
	if doc.decision.action == "in_flight":
		return acker.transient()
	return acker.reconcile(ErpnextDocumentRef(doctype=doc.doctype, name=found.name), doc.decision.message)


def _payload(
	work_item: PostingWorkItem, doc: PlannedDocument, body: OpeningLedgerPosting, site: _LedgerSite
) -> dict:
	if doc.doctype == JOURNAL_ENTRY:
		return build_opening_journal(
			doc,
			company=site.company,
			cost_center=site.cost_center,
			source_system=work_item.source_system,
			accountant=body.accountant.name,
		)
	return build_opening_invoice(
		doc,
		company=site.company,
		currency=site.currency,
		temporary_opening=site.temporary_opening,
		cost_center=site.cost_center,
		source_system=work_item.source_system,
	)


def _create(
	work_item: PostingWorkItem,
	doc: PlannedDocument,
	port: OpeningErpPort,
	body: OpeningLedgerPosting,
	site: _LedgerSite,
	acker: _Acker,
) -> str | None:
	"""Submit one document and check its Temporary Opening effect. Returns the ack outcome when the batch halts."""
	try:
		name = port.submit(_payload(work_item, doc, body, site))
	except OpeningDuplicateProvenance as exc:
		# A race: the next run re-classifies, never resubmits.
		raise OpeningTransient(str(exc)) from exc
	ref = ErpnextDocumentRef(doctype=doc.doctype, name=name)
	acker.created = ref
	doc.created = ref
	effect = port.effect(doc.doctype, name, site.temporary_opening)
	if effect != doc.effect:
		return acker.reconcile(ref, f"Temporary Opening moved {effect}, expected {doc.effect}")
	return None


def _ack_ref(
	planned: list[PlannedDocument], first_part: ErpnextDocumentRef | None
) -> ErpnextDocumentRef | None:
	"""The ack's documentRef: the Journal Entry, else the last opening invoice, else the first stock part."""
	refs = [d.ref for d in planned if d.ref is not None]
	for doctype in (JOURNAL_ENTRY, PURCHASE_INVOICE, SALES_INVOICE):
		mine = [r for r in refs if r.doctype == doctype]
		if mine:
			return mine[-1]
	return first_part
