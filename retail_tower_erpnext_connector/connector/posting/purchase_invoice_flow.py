# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""The ``purchase_invoice`` leg (RT-1692, W10 I-10c; posting feed 1.19.0-draft): one supplier invoice as one
submitted ERPNext Purchase Invoice, exactly once, verified, never faked.

Pure orchestration over an injected :class:`PurchaseInvoicePort` (``frappe_purchase_port`` in production). What it
guarantees (plan Confluence page 105381890, sections 3 and 6; posting feed 1.19.0-draft):

  - ``basis: receipts`` bills Purchase Receipts the Connector already posted: each row names its receipt and receipt
    row (``purchase_receipt`` / ``pr_detail``), found by the receipt's provenance key and the row's ``rt_line_ref``,
    and the invoice moves no stock (``update_stock = 0``). A receipt that is not posted yet is ``failed_transient``
    (Backend-Core re-offers it); one that is cancelled, of another supplier, or has no such row refuses the invoice;
  - ``basis: direct`` receives and bills in one document (``update_stock = 1``, the store warehouse), and its
    Stock Ledger is read back like a receipt's;
  - each row at the Retail Tower unit cost, verbatim (net of VAT, no pricing rule); the Connector never re-prices;
  - ``vatApplies``: the tenant must be VAT-registered (its sales template switch is on, RT-1688), else the invoice
    is refused; the Input VAT 14% row comes from the ``RT VAT 14% purchase`` template and ERPNext computes it. The
    Connector does no tax maths: it reads ERPNext's own grand total of the inserted Draft and refuses to submit when
    it differs from ``supplierTotal`` by more than 0.01 per line;
  - after the write the payable credited to the Supplier must be the document's grand total. A mismatch on a
    persisted document is ``reconciliation_required``, never a false ``posted``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Protocol

from .contracts import ErpnextDocumentRef, PostingWorkItem, PurchaseInvoicePosting
from .count_flow import SiteStamp
from .idempotency import IdempotencyStore
from .purchase_flow import (
	PURCHASE_RECEIPT,
	Decision,
	ExistingPurchase,
	PurchaseDuplicateProvenance,
	PurchaseErpPort,
	PurchaseRow,
	PurchaseTransient,
	StockLedgerRow,
	_check_currency_items_and_costs,
	_refuse,
	classify_existing,
	posting_stamp,
	receipt_verification_problem,
)
from .transfer_flow import _Acker, _record
from .uom import UomMap

PURCHASE_INVOICE = "Purchase Invoice"
TOLERANCE_PER_LINE = Decimal("0.01")


@dataclass(frozen=True)
class ReceiptLine:
	"""One row of a posted Purchase Receipt: its row name, the Retail Tower line it carries and its Item."""

	row_name: str
	line_ref: str | None
	item_code: str
	warehouse: str | None = None  # the row's receiving warehouse (read for a return)


@dataclass(frozen=True)
class InvoiceTotals:
	"""A submitted invoice as the ledger shows it: its grand total and the payable credited to the Supplier."""

	grand_total: str
	payable: str


class PurchaseInvoicePort(PurchaseErpPort, Protocol):
	"""The receipt port plus what an invoice needs."""

	def vat_registered(self) -> bool: ...

	def purchase_tax_rows(self) -> tuple[str, list[dict]] | None: ...

	def receipt_lines(self, name: str) -> list[ReceiptLine]: ...

	def submit_checked(
		self, payload: dict, check: Callable[[str], str | None], settle_to: str | None = None
	) -> str:
		"""Insert the Draft, judge its grand total with ``check``, then (``settle_to``) bring the grand total to
		exactly that amount with a rounding row before submitting."""
		...

	def invoice_totals(self, name: str) -> InvoiceTotals: ...


@dataclass(frozen=True)
class _Link:
	receipt: str
	row_name: str


# ---------------------------------------------------------------------------------------------
# Pure rules
# ---------------------------------------------------------------------------------------------


def invoice_shape_problem(work_item: PostingWorkItem, body: PurchaseInvoicePosting) -> str | None:
	"""The rules JSON Schema cannot express (RT-1690 note), or ``None``."""
	expected = f"supplier_invoice:{body.invoice_ref}"
	if work_item.external_id.lower() != expected.lower():
		return f"externalId {work_item.external_id!r} is not the provenance key {expected!r}"
	if len({line.line_ref for line in body.lines}) != len(body.lines):
		return "lineRef is not unique within the invoice"
	billed = [line.receipt_line_ref for line in body.lines if line.receipt_line_ref is not None]
	if len(set(billed)) != len(billed):
		return "a receipt line is billed twice within the invoice"
	return None


def total_problem(grand_total: str, supplier_total: str, line_count: int) -> str | None:
	"""ERPNext's grand total against the supplier's printed total, within 0.01 per line."""
	difference = abs(Decimal(grand_total) - Decimal(supplier_total))
	allowed = TOLERANCE_PER_LINE * line_count
	if difference > allowed:
		return (
			f"ERPNext's grand total {grand_total} differs from the supplier total {supplier_total} by {difference}, "
			f"more than {allowed} ({line_count} line(s) x 0.01)"
		)
	return None


def invoice_rows(body: PurchaseInvoicePosting) -> tuple[PurchaseRow, ...]:
	"""The intent's rows as compared with an existing invoice (Item, quantity, rate; the warehouse is not)."""
	return tuple(PurchaseRow(line.item_code, line.quantity, line.unit_cost, "") for line in body.lines)


def _without_warehouse(doc: ExistingPurchase) -> ExistingPurchase:
	return replace(doc, rows=tuple(replace(r, warehouse="") for r in doc.rows))


def build_invoice(
	body: PurchaseInvoicePosting,
	*,
	company: str,
	supplier: str,
	stamp: SiteStamp,
	provenance: tuple[str, str],
	stock_uoms: dict[str, str],
	links: dict[str, _Link],
	taxes: tuple[str, list[dict]] | None,
) -> dict:
	"""The Purchase Invoice payload: one row per line at the Retail Tower unit cost; the VAT row when it applies."""
	direct = body.basis == "direct"
	items = []
	for line in body.lines:
		row = {
			"item_code": line.item_code,
			"qty": line.quantity,
			"uom": stock_uoms[line.item_code],
			"stock_uom": stock_uoms[line.item_code],
			"conversion_factor": 1,
			"rate": line.unit_cost,
			"price_list_rate": line.unit_cost,
			"rt_line_ref": line.line_ref,
		}
		if direct:
			row["warehouse"] = body.warehouse
		elif line.line_ref in links:
			link = links[line.line_ref]
			row["purchase_receipt"] = link.receipt
			row["pr_detail"] = link.row_name
		items.append(row)
	payload = {
		"doctype": PURCHASE_INVOICE,
		"company": company,
		"supplier": supplier,
		"currency": body.currency_code,
		"conversion_rate": 1,
		"set_posting_time": 1,
		"posting_date": stamp.posting_date,
		"posting_time": stamp.posting_time,
		"bill_no": body.supplier_invoice_number,
		"bill_date": body.supplier_invoice_date or stamp.posting_date,
		# RTV-127: an older invoice may already be overdue on the day it posts, which ERPNext refuses.
		"due_date": max(body.due_date, stamp.posting_date) if body.supplier_invoice_date else body.due_date,
		"update_stock": 1 if direct else 0,
		"ignore_pricing_rule": 1,
		"disable_rounded_total": 1,
		"taxes_and_charges": taxes[0] if taxes else "",
		"taxes": [dict(row) for row in taxes[1]] if taxes else [],
		"rt_source_system": provenance[0],
		"rt_external_id": provenance[1],
		"items": items,
	}
	if direct:
		payload["set_warehouse"] = body.warehouse
	return payload


def invoice_verification_problem(totals: InvoiceTotals, supplier_total: str) -> str | None:
	"""The Supplier is credited with exactly the grand total, and that total is exactly the supplier's.

	Owner decision 2026-12-03 (option A, accountant sign-off pending): the invoice owes what the supplier's document
	says; ERPNext's per-line VAT rounding difference (within the tolerance) goes to the Company's Round Off account,
	so a payment of the stated total settles it."""
	if Decimal(totals.payable) != Decimal(totals.grand_total):
		return f"the Supplier is credited {totals.payable}, the grand total is {totals.grand_total}"
	if Decimal(totals.grand_total) != Decimal(supplier_total):
		return f"the grand total is {totals.grand_total}, the supplier total is {supplier_total}"
	return None


# ---------------------------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------------------------


def post_invoice(
	work_item: PostingWorkItem,
	acker: _Acker,
	store: IdempotencyStore,
	port: PurchaseInvoicePort,
	env: tuple[str, UomMap],
) -> str:
	site_tz, uom_map = env
	body = work_item.purchase_invoice
	assert body is not None  # parse guarantees the kind's own body
	problem = invoice_shape_problem(work_item, body)
	if problem:
		raise _refuse("invalid_shape", problem)
	try:
		stamp = posting_stamp(work_item.business_date, body.recorded_at, site_tz)
	except ValueError as exc:
		raise _refuse("invalid_shape", str(exc)) from exc
	if not port.indexes_ready():
		return acker.transient()
	company = port.company()
	rows = invoice_rows(body)
	supplier = port.ensure_supplier(body.supplier)
	docs = port.existing_documents(PURCHASE_INVOICE, work_item.source_system, work_item.external_id)
	decision = classify_existing([_without_warehouse(d) for d in docs], rows, supplier, stamp)
	if decision.action != "proceed":
		return _existing(work_item, acker, store, port, decision, body)
	facts = _check_currency_items_and_costs(body, port, company, uom_map, "invoice")
	if body.basis == "direct":
		problem = port.warehouse_problem(body.warehouse or "", company)
		if problem:
			raise _refuse("unmapped_bucket", f"warehouse {body.warehouse!r}: {problem}")
	taxes = _taxes(body, port)
	links = {} if body.basis == "direct" else _receipt_links(work_item, body, port, supplier)
	payload = build_invoice(
		body,
		company=company,
		supplier=supplier,
		stamp=stamp,
		provenance=(work_item.source_system, work_item.external_id),
		stock_uoms={code: f.stock_uom for code, f in facts.items() if f.stock_uom},
		links=links,
		taxes=taxes,
	)
	try:
		name = port.submit_checked(
			payload,
			lambda grand_total: total_problem(grand_total, body.supplier_total, len(body.lines)),
			body.supplier_total,
		)
	except PurchaseDuplicateProvenance:
		docs = port.existing_documents(PURCHASE_INVOICE, work_item.source_system, work_item.external_id)
		decision = classify_existing([_without_warehouse(d) for d in docs], rows, supplier, stamp)
		if decision.action == "proceed":
			return acker.transient()
		return _existing(work_item, acker, store, port, decision, body)
	ref = ErpnextDocumentRef(doctype=PURCHASE_INVOICE, name=name)
	acker.created = ref
	problem = _verification_problem(port, name, body)
	if problem:
		return acker.reconcile(ref, f"verification failed: {problem}")
	_record(store, work_item, ref)
	return acker.posted(ref)


def _taxes(body: PurchaseInvoicePosting, port: PurchaseInvoicePort) -> tuple[str, list[dict]] | None:
	if not body.vat_applies:
		return None
	if not port.vat_registered():
		raise _refuse(
			"vat_not_registered",
			"vatApplies is true but the tenant's VAT switch (RT VAT 14% included) is off",
		)
	taxes = port.purchase_tax_rows()
	if taxes is None:
		# The site has not run the VAT step version 2 yet: pause until an operator applies it, never post net.
		raise PurchaseTransient("the purchase VAT template RT VAT 14% purchase is not provisioned")
	return taxes


def _receipt_links(
	work_item: PostingWorkItem, body: PurchaseInvoicePosting, port: PurchaseInvoicePort, supplier: str
) -> dict[str, _Link]:
	"""Each invoice line's receipt and receipt row, from the receipts the Connector posted."""
	by_line: dict[str, _Link] = {}
	items: dict[str, str] = {}
	for external_id in body.against_receipts:
		receipt = _posted_receipt(work_item, external_id, port, supplier)
		for row in port.receipt_lines(receipt):
			if not row.line_ref:
				continue
			if row.line_ref in by_line and by_line[row.line_ref].receipt != receipt:
				# The last receipt must never silently win: the line's receipt is ambiguous.
				raise _refuse(
					"receipt_not_billable",
					f"receipt line {row.line_ref} is on both {by_line[row.line_ref].receipt} and {receipt}",
				)
			by_line[row.line_ref] = _Link(receipt, row.row_name)
			items[row.line_ref] = row.item_code
	links: dict[str, _Link] = {}
	for line in body.lines:
		ref = line.receipt_line_ref or ""
		if not ref and body.supplier_invoice_date is not None:
			# A receipt from before the books start: the row bills no receipt and clears the opening figure.
			continue
		if ref not in by_line:
			raise _refuse(
				"receipt_not_billable", f"receipt line {ref} is not a line of the receipts the invoice names"
			)
		if items[ref] != line.item_code:
			raise _refuse(
				"receipt_not_billable",
				f"receipt line {ref} is Item {items[ref]!r}, the invoice line bills {line.item_code!r}",
			)
		links[line.line_ref] = by_line[ref]
	return links


def _posted_receipt(
	work_item: PostingWorkItem, external_id: str, port: PurchaseInvoicePort, supplier: str
) -> str:
	docs = port.existing_documents(PURCHASE_RECEIPT, work_item.source_system, external_id)
	submitted = [d for d in docs if d.docstatus == 1]
	if not docs or (not submitted and any(d.docstatus == 0 for d in docs)):
		# Not posted yet (or still a Draft): Backend-Core re-offers the invoice once the receipt is posted.
		raise PurchaseTransient(f"receipt {external_id} is not posted yet")
	if len(submitted) != 1:
		raise _refuse("receipt_not_billable", f"receipt {external_id} is cancelled or posted more than once")
	if submitted[0].supplier != supplier:
		raise _refuse(
			"receipt_not_billable",
			f"receipt {external_id} is from {submitted[0].supplier!r}, not {supplier!r}",
		)
	return submitted[0].name


def _verification_problem(port: PurchaseInvoicePort, name: str, body: PurchaseInvoicePosting) -> str | None:
	problem = invoice_verification_problem(port.invoice_totals(name), body.supplier_total)
	if problem or body.basis != "direct":
		return problem
	rows = tuple(
		PurchaseRow(line.item_code, line.quantity, line.unit_cost, body.warehouse or "")
		for line in body.lines
	)
	ledger: list[StockLedgerRow] = port.read_back(PURCHASE_INVOICE, name)
	return receipt_verification_problem(rows, ledger)


def _existing(
	work_item: PostingWorkItem,
	acker: _Acker,
	store: IdempotencyStore,
	port: PurchaseInvoicePort,
	decision: Decision,
	body: PurchaseInvoicePosting,
) -> str:
	doc = decision.document
	assert doc is not None
	if decision.action == "in_flight":
		return acker.transient()
	ref = ErpnextDocumentRef(doctype=PURCHASE_INVOICE, name=doc.name)
	if decision.action == "reconcile":
		return acker.reconcile(ref, decision.message)
	acker.created = ref  # it exists: an unexpected read-back failure reconciles it, never rejects as unposted
	problem = _verification_problem(port, doc.name, body)
	if problem:
		return acker.reconcile(ref, f"verification failed on the existing document: {problem}")
	_record(store, work_item, ref)
	return acker.posted(ref)
