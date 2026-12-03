# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""The purchase posting legs (RT-1692, W10 I-10c; posting feed 1.19.0-draft): ERPNext's native buying documents,
exactly once, verified, never faked.

Pure orchestration over an injected :class:`PurchaseErpPort` (the Frappe-backed adapter is
``frappe_purchase_port``; nothing here imports frappe, so every branch is unit-tested locally). This module holds
the ``purchase_receipt`` leg and the rules the other purchase legs share; ``purchase_invoice_flow`` holds the invoice
leg, ``supplier_payment_flow`` the payment, ``purchase_return_flow`` the return pair, and ``purchase_posting`` routes
a work item to its leg. Every purchase kind stays held back from the heartbeat until Backend-Core emits them.

What the receipt leg guarantees (plan Confluence page 105381890, sections 3 and 6):

  - one goods receipt is ONE submitted Purchase Receipt from the mirrored Supplier into the store warehouse, each
    row at the Retail Tower unit cost (net of VAT) verbatim: ERPNext's own stock ledger then holds a FIFO layer at
    exactly that cost, which is the cost the COGS of a later sale is taken at. The Connector never re-prices;
  - one bad line, Item, unit or warehouse refuses the WHOLE receipt before anything is written
    (``permanently_rejected``), never a partial post;
  - the posting date is the work item's ``businessDate`` (as for a sale), never "now"; the time is the local time
    of ``recordedAt`` on that date, else the end of that day;
  - the receipt posts only in the Company currency (a foreign-currency purchase is not decided yet, RT-1690 note);
  - the ERPNext Supplier is the one mirrored by the Retail Tower ``supplierRef`` (``rt_supplier_ref``, unique):
    created when missing, its name and tax id updated from Retail Tower when they changed;
  - exactly once: the provenance key ``rt_source_system`` / ``rt_external_id`` is looked up across Draft, submitted
    AND cancelled documents before anything is created, with the same fail-closed rules as the transfer legs;
  - after the write the Stock Ledger must show exactly the intent: plus the quantity at the warehouse, at the
    unit cost. A mismatch on a persisted document is ``reconciliation_required``, never a false ``posted``.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

from .contracts import (
	ErpnextDocumentRef,
	PostingWorkItem,
	PurchaseInvoicePosting,
	PurchaseReceiptPosting,
	PurchaseSupplier,
)
from .count_flow import CountDuplicateProvenance, CountRefused, CountTransient, SiteStamp, site_stamp
from .idempotency import IdempotencyStore
from .posting_time import format_time
from .transfer_flow import _Acker, _record
from .uom import UnmappedUnit, UomMap

PURCHASE_RECEIPT = "Purchase Receipt"
END_OF_DAY = "23:59:59.000000"  # the HH:MM:SS.ffffff form site_stamp and format_time use

PurchaseTransient = CountTransient
PurchaseRefused = CountRefused
PurchaseDuplicateProvenance = CountDuplicateProvenance

# Refusal code -> the existing RejectionReason.category it is reported as; every other code is `validation`.
_ACK_CATEGORY = {
	"closed_period": "closed_period",
	"unmapped_item": "unmapped_item",
	"back_dated_permission": "other",
	"provenance_conflict": "other",
}


@dataclass(frozen=True)
class PurchaseItemFacts:
	"""What the site says about one Item."""

	exists: bool
	stock_uom: str | None = None
	is_stock_item: bool = True
	has_batch_no: bool = False
	has_serial_no: bool = False


@dataclass(frozen=True)
class PurchaseRow:
	"""One receipt row, as intended or as found: Item, quantity, unit cost and warehouse."""

	item_code: str
	qty: str
	rate: str
	warehouse: str


@dataclass(frozen=True)
class ExistingPurchase:
	"""One purchase document found by provenance (Draft, submitted or cancelled)."""

	name: str
	docstatus: int
	supplier: str
	posting_date: str
	posting_time: str
	rows: tuple[PurchaseRow, ...]
	in_flight: bool = False
	failure: str | None = None
	return_against: str | None = None  # a return document's original (None for any other document)


@dataclass(frozen=True)
class StockLedgerRow:
	"""One Stock Ledger Entry of a posted document: Item, Warehouse, signed quantity and incoming rate."""

	item_code: str
	warehouse: str
	actual_qty: str
	incoming_rate: str


class PurchaseErpPort(Protocol):
	"""Everything the legs need from the site. Transient failures raise :class:`PurchaseTransient`."""

	def indexes_ready(self) -> bool: ...

	def company(self) -> str: ...

	def company_currency(self, company: str) -> str: ...

	def rate_precision(self, currency: str) -> int: ...

	def item_facts(self, item_codes: list[str]) -> dict[str, PurchaseItemFacts]: ...

	def warehouse_problem(self, warehouse: str, company: str) -> str | None: ...

	def ensure_supplier(self, supplier: PurchaseSupplier) -> str: ...

	def existing_documents(
		self, doctype: str, source_system: str, external_id: str
	) -> list[ExistingPurchase]: ...

	def submit(self, payload: dict) -> str: ...

	def read_back(self, doctype: str, name: str) -> list[StockLedgerRow]: ...

	def commit(self) -> None: ...


@dataclass(frozen=True)
class Decision:
	"""What an existing-document lookup means: ``proceed``, ``echo``, ``in_flight`` or ``reconcile``."""

	action: str
	document: ExistingPurchase | None = None
	message: str = ""


# ---------------------------------------------------------------------------------------------
# Pure rules
# ---------------------------------------------------------------------------------------------


def _refuse(code: str, message: str) -> PurchaseRefused:
	return PurchaseRefused(code, message)


def receipt_shape_problem(work_item: PostingWorkItem, body: PurchaseReceiptPosting) -> str | None:
	"""The rules JSON Schema cannot express (RT-1690 note), or ``None``."""
	expected = f"goods_receipt:{body.receipt_ref}"
	if work_item.external_id.lower() != expected.lower():
		return f"externalId {work_item.external_id!r} is not the provenance key {expected!r}"
	if len({line.line_ref for line in body.lines}) != len(body.lines):
		return "lineRef is not unique within the receipt"
	return None


def posting_stamp(business_date: str, recorded_at: str, site_tz: str) -> SiteStamp:
	"""``businessDate`` at the local time of ``recordedAt`` when that falls on it, else at the end of the day."""
	local = site_stamp(recorded_at, site_tz)
	if local.posting_date == business_date:
		return local
	return SiteStamp(business_date, END_OF_DAY)


def _mapped_unit(uom_map: UomMap, unit: str) -> str | None:
	try:
		return uom_map.resolve(unit)
	except UnmappedUnit:
		return None


def _decimals(value: str) -> int:
	exponent = Decimal(value).normalize().as_tuple().exponent
	return max(0, -exponent) if isinstance(exponent, int) else 0


def item_problem(code: str, facts: PurchaseItemFacts | None, unit: str, uom_map: UomMap) -> None:
	"""Raise the typed refusal of one line, or return. Order: Item, stock, tracking, unit."""
	if facts is None or not facts.exists:
		raise _refuse("unmapped_item", f"Item {code!r} does not exist on this site")
	if not facts.is_stock_item:
		raise _refuse("not_a_stock_item", f"Item {code!r} is not a stock Item; a goods receipt moves stock")
	if facts.has_serial_no or facts.has_batch_no:
		# A tracked receipt needs the supplier's Batch or serial numbers, which the feed does not carry yet.
		raise _refuse("tracked_item_unsupported", f"Item {code!r} is Batch or serial tracked")
	mapped = _mapped_unit(uom_map, unit)
	if mapped is None:
		raise _refuse("uom_mismatch", f"unit {unit!r} is not in the Connector UOM map")
	if facts.stock_uom != mapped:
		raise _refuse(
			"uom_mismatch",
			f"unit {unit!r} maps to {mapped!r}, not the stock UOM {facts.stock_uom!r} of {code!r}",
		)


def receipt_rows(body: PurchaseReceiptPosting) -> tuple[PurchaseRow, ...]:
	return tuple(
		PurchaseRow(line.item_code, line.quantity, line.unit_cost, body.warehouse) for line in body.lines
	)


def build_receipt(
	body: PurchaseReceiptPosting,
	*,
	company: str,
	supplier: str,
	stamp: SiteStamp,
	source_system: str,
	external_id: str,
	stock_uoms: dict[str, str],
) -> dict:
	"""The Purchase Receipt payload: one row per line at the Retail Tower unit cost, no pricing rule, no taxes."""
	return {
		"doctype": PURCHASE_RECEIPT,
		"company": company,
		"supplier": supplier,
		"currency": body.currency_code,
		"conversion_rate": 1,
		"set_posting_time": 1,
		"posting_date": stamp.posting_date,
		"posting_time": stamp.posting_time,
		"set_warehouse": body.warehouse,
		"supplier_delivery_note": body.supplier_delivery_note,
		"ignore_pricing_rule": 1,
		"disable_rounded_total": 1,
		# A receipt carries no VAT (the supplier invoice does): no template and no rows, so a default template or
		# Tax Rule never lands in the valuation. The read-back checks the incoming rate is the unit cost.
		"taxes_and_charges": "",
		"taxes": [],
		"rt_source_system": source_system,
		"rt_external_id": external_id,
		"items": [
			{
				"item_code": line.item_code,
				"qty": line.quantity,
				"received_qty": line.quantity,
				"uom": stock_uoms[line.item_code],
				"stock_uom": stock_uoms[line.item_code],
				"conversion_factor": 1,
				"rate": line.unit_cost,
				"price_list_rate": line.unit_cost,
				"warehouse": body.warehouse,
				"rt_line_ref": line.line_ref,
			}
			for line in body.lines
		],
	}


def _row_keys(rows: tuple[PurchaseRow, ...]) -> list[tuple[str, str, Decimal, Decimal]]:
	return sorted((r.item_code, r.warehouse, Decimal(r.qty), Decimal(r.rate)) for r in rows)


def document_mismatch(
	existing: ExistingPurchase, rows: tuple[PurchaseRow, ...], supplier: str, stamp: SiteStamp
) -> str | None:
	"""Why an existing SUBMITTED document is not this intent, or ``None`` when it matches."""
	if (
		existing.posting_date != stamp.posting_date
		or format_time(existing.posting_time) != stamp.posting_time
	):
		return f"{existing.name} is stamped {existing.posting_date} {existing.posting_time}, not the intent's time"
	if existing.supplier != supplier:
		return f"{existing.name} is from supplier {existing.supplier!r}, the intent is from {supplier!r}"
	if _row_keys(existing.rows) != _row_keys(rows):
		return f"{existing.name} rows differ from the intent"
	return None


def classify_existing(
	docs: list[ExistingPurchase], rows: tuple[PurchaseRow, ...], supplier: str, stamp: SiteStamp
) -> Decision:
	"""Draft-aware, fail-closed: only an empty lookup lets a new document be created."""
	if not docs:
		return Decision("proceed")
	submitted = [d for d in docs if d.docstatus == 1]
	if len(submitted) > 1:
		return Decision("reconcile", submitted[0], f"{len(submitted)} submitted documents carry this key")
	if submitted:
		why = document_mismatch(submitted[0], rows, supplier, stamp)
		return Decision("reconcile", submitted[0], why) if why else Decision("echo", submitted[0])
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


def receipt_verification_problem(rows: tuple[PurchaseRow, ...], ledger: list[StockLedgerRow]) -> str | None:
	"""The ledger shows exactly the intent: plus each quantity at its warehouse, at its unit cost.

	Keyed by cost too, so a ledger that splits the same total quantity differently across the intent's costs
	(``9 @ 10 + 1 @ 20`` for ``1 @ 10 + 9 @ 20``) is a mismatch."""
	expected: dict[tuple[str, str, Decimal], Decimal] = defaultdict(Decimal)
	for row in rows:
		expected[(row.item_code, row.warehouse, Decimal(row.rate))] += Decimal(row.qty)
	actual: dict[tuple[str, str, Decimal], Decimal] = defaultdict(Decimal)
	for entry in ledger:
		actual[(entry.item_code, entry.warehouse, Decimal(entry.incoming_rate))] += Decimal(entry.actual_qty)
	for key in sorted(set(expected) | set(actual)):
		item, warehouse, rate = key
		want, got = expected.get(key), actual.get(key)
		if want is None:
			return f"unexpected Stock Ledger Entry for {item} at {warehouse}: received {got} at {rate}"
		if got is None:
			return f"no Stock Ledger Entry read back for {item} at {warehouse} at {rate}"
		if got != want:
			return f"{item} at {warehouse}: ledger moved {got} at {rate}, expected {want}"
	return None


# ---------------------------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------------------------


def _check_currency_items_and_costs(
	body: PurchaseReceiptPosting | PurchaseInvoicePosting,
	port: PurchaseErpPort,
	company: str,
	uom_map: UomMap,
	noun: str,
) -> dict[str, PurchaseItemFacts]:
	"""Refuse (fail closed) a document whose currency, Items, units or costs the site cannot post as sent."""
	currency = port.company_currency(company)
	if body.currency_code != currency:
		raise _refuse(
			"currency_mismatch", f"the {noun} is in {body.currency_code}, the Company posts in {currency}"
		)
	precision = port.rate_precision(currency)
	facts = port.item_facts(sorted({line.item_code for line in body.lines}))
	for line in body.lines:
		item_problem(line.item_code, facts.get(line.item_code), line.unit, uom_map)
		if _decimals(line.unit_cost) > precision:
			# ERPNext would round the rate, and the stock would be valued at a cost Retail Tower never sent.
			raise _refuse(
				"cost_precision",
				f"unitCost {line.unit_cost} of {line.item_code!r} has more than the {precision} decimal places "
				"the site keeps for a rate",
			)
	return facts


def post_receipt(
	work_item: PostingWorkItem,
	acker: _Acker,
	store: IdempotencyStore,
	port: PurchaseErpPort,
	env: tuple[str, UomMap],
) -> str:
	site_tz, uom_map = env
	body = work_item.purchase_receipt
	assert body is not None  # parse guarantees the kind's own body
	problem = receipt_shape_problem(work_item, body)
	if problem:
		raise _refuse("invalid_shape", problem)
	try:
		stamp = posting_stamp(work_item.business_date, body.recorded_at, site_tz)
	except ValueError as exc:
		raise _refuse("invalid_shape", str(exc)) from exc
	if not port.indexes_ready():
		return acker.transient()  # the unique provenance index is absent: pause, never post unguarded
	company = port.company()
	rows = receipt_rows(body)
	# The Supplier mirror comes first: the lookup compares the existing document's supplier with it.
	supplier = port.ensure_supplier(body.supplier)
	docs = port.existing_documents(PURCHASE_RECEIPT, work_item.source_system, work_item.external_id)
	decision = classify_existing(docs, rows, supplier, stamp)
	if decision.action != "proceed":
		return _existing(work_item, acker, store, port, decision, rows)
	facts = _check_currency_items_and_costs(body, port, company, uom_map, "receipt")
	problem = port.warehouse_problem(body.warehouse, company)
	if problem:
		raise _refuse("unmapped_bucket", f"warehouse {body.warehouse!r}: {problem}")
	payload = build_receipt(
		body,
		company=company,
		supplier=supplier,
		stamp=stamp,
		source_system=work_item.source_system,
		external_id=work_item.external_id,
		stock_uoms={code: f.stock_uom for code, f in facts.items() if f.stock_uom},
	)
	try:
		name = port.submit(payload)
	except PurchaseDuplicateProvenance:
		# A race or a crash window: a document with this key exists now. Re-classify, never resubmit.
		docs = port.existing_documents(PURCHASE_RECEIPT, work_item.source_system, work_item.external_id)
		decision = classify_existing(docs, rows, supplier, stamp)
		if decision.action == "proceed":
			return acker.transient()
		return _existing(work_item, acker, store, port, decision, rows)
	ref = ErpnextDocumentRef(doctype=PURCHASE_RECEIPT, name=name)
	acker.created = ref
	problem = receipt_verification_problem(rows, port.read_back(PURCHASE_RECEIPT, name))
	if problem:
		return acker.reconcile(ref, f"verification failed: {problem}")
	_record(store, work_item, ref)
	return acker.posted(ref)


def _existing(
	work_item: PostingWorkItem,
	acker: _Acker,
	store: IdempotencyStore,
	port: PurchaseErpPort,
	decision: Decision,
	rows: tuple[PurchaseRow, ...],
) -> str:
	doc = decision.document
	assert doc is not None
	if decision.action == "in_flight":
		return acker.transient()  # never resubmit a Draft someone is already submitting
	ref = ErpnextDocumentRef(doctype=PURCHASE_RECEIPT, name=doc.name)
	if decision.action == "reconcile":
		return acker.reconcile(ref, decision.message)
	# Echo only after the ledger is read back again (a crash may have hit between submit and verification).
	acker.created = ref  # it exists: an unexpected read-back failure reconciles it, never rejects as unposted
	problem = receipt_verification_problem(rows, port.read_back(PURCHASE_RECEIPT, doc.name))
	if problem:
		return acker.reconcile(ref, f"verification failed on the existing document: {problem}")
	_record(store, work_item, ref)
	return acker.posted(ref)
