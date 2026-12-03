# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""The ``purchase_return`` leg (RT-1692, W10 I-10c; posting feed 1.19.0-draft): goods returned to their supplier as
ERPNext's native return documents, exactly once each, verified, never faked.

Pure orchestration over an injected :class:`PurchaseReturnPort` (``frappe_purchase_port`` in production). What it
guarantees (plan Confluence page 105381890; posting feed 1.19.0-draft):

  - the goods leave as a Purchase Receipt RETURN (``is_return``) against the receipt the Connector posted, built by
    ERPNext's own ``make_return_doc`` (the original row, rate and taxes), with only the returned rows at the returned
    quantity. The Connector never prices a return;
  - when the receipt was billed (``invoiceExternalId``), a debit note follows: a Purchase Invoice return against that
    invoice, also from ``make_return_doc`` (its VAT row included), for the same rows and quantities;
  - each document carries the work item's provenance key on its own doctype, so each is posted exactly once: a retry
    after the receipt return posted echoes it and goes on to the debit note;
  - the receipt or invoice not posted yet is ``failed_transient``; one cancelled, of another supplier, or without a
    returned row refuses the WHOLE return before anything is written;
  - after each write: the Stock Ledger shows exactly minus each quantity at the warehouse, and the debit note credits
    back exactly its (negative) grand total to the Supplier. A mismatch is ``reconciliation_required``.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

from .contracts import ErpnextDocumentRef, PostingWorkItem, PurchaseReturnPosting
from .count_flow import SiteStamp
from .idempotency import IdempotencyStore
from .purchase_flow import (
	PURCHASE_RECEIPT,
	ExistingPurchase,
	PurchaseDuplicateProvenance,
	PurchaseErpPort,
	PurchaseTransient,
	StockLedgerRow,
	_refuse,
	posting_stamp,
)
from .purchase_invoice_flow import PURCHASE_INVOICE, InvoiceTotals, ReceiptLine
from .transfer_flow import _Acker, _record
from .uom import UomMap


@dataclass(frozen=True)
class InvoiceLine:
	"""One row of a posted Purchase Invoice: its row name and the receipt row it bills (``pr_detail``)."""

	row_name: str
	pr_detail: str | None


class PurchaseReturnPort(PurchaseErpPort, Protocol):
	"""The purchase port plus what a return needs."""

	def receipt_lines(self, name: str) -> list[ReceiptLine]: ...

	def invoice_lines(self, name: str) -> list[InvoiceLine]: ...

	def make_return(self, doctype: str, against: str, qty_by_row: dict[str, str], header: dict) -> dict: ...

	def invoice_totals(self, name: str) -> InvoiceTotals: ...

	def return_rows(self, doctype: str, name: str) -> dict[str, str]:
		"""A return document's original-row links and the (positive) quantity returned against each."""
		...


@dataclass(frozen=True)
class _Plan:
	receipt: str
	invoice: str | None
	receipt_rows: dict[str, str]  # original receipt row name -> returned quantity
	invoice_rows: dict[str, str]  # original invoice row name -> returned quantity
	expected: dict[tuple[str, str], Decimal]  # (Item, warehouse) -> signed ledger quantity


# ---------------------------------------------------------------------------------------------
# Pure rules
# ---------------------------------------------------------------------------------------------


def return_shape_problem(work_item: PostingWorkItem, body: PurchaseReturnPosting) -> str | None:
	expected = f"supplier_return:{body.return_ref}"
	if work_item.external_id.lower() != expected.lower():
		return f"externalId {work_item.external_id!r} is not the provenance key {expected!r}"
	if len({line.line_ref for line in body.lines}) != len(body.lines):
		return "lineRef is not unique within the return"
	if len({line.receipt_line_ref for line in body.lines}) != len(body.lines):
		return "a receipt line is returned twice within the return"
	return None


def ledger_qty_problem(expected: dict[tuple[str, str], Decimal], ledger: list[StockLedgerRow]) -> str | None:
	"""The ledger moved exactly the expected signed quantity per Item and warehouse, and nothing else."""
	actual: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
	for entry in ledger:
		actual[(entry.item_code, entry.warehouse)] += Decimal(entry.actual_qty)
	for key in sorted(set(expected) | set(actual)):
		want, got = expected.get(key), actual.get(key)
		if want is None:
			return f"unexpected Stock Ledger Entry for {key[0]} at {key[1]}"
		if got is None:
			return f"no Stock Ledger Entry read back for {key[0]} at {key[1]}"
		if got != want:
			return f"{key[0]} at {key[1]}: ledger moved {got}, expected {want}"
	return None


def _single_posted(docs: list[ExistingPurchase], what: str, supplier: str) -> ExistingPurchase:
	"""The one submitted document a return goes against; transient while not posted, refused otherwise."""
	submitted = [d for d in docs if d.docstatus == 1]
	if not docs or (not submitted and any(d.docstatus == 0 for d in docs)):
		raise PurchaseTransient(f"{what} is not posted yet")
	if len(submitted) != 1:
		raise _refuse("return_not_allowed", f"{what} is cancelled or posted more than once")
	if submitted[0].supplier != supplier:
		raise _refuse("return_not_allowed", f"{what} is from {submitted[0].supplier!r}, not {supplier!r}")
	return submitted[0]


def _moment(posting_date: str, posting_time: str) -> tuple[str, Decimal]:
	"""A comparable (date, seconds) for ERPNext's posting date and time (``9:00:00`` or ``09:00:00.000000``)."""
	hours, minutes, seconds = posting_time.split(":")
	return posting_date, Decimal(hours) * 3600 + Decimal(minutes) * 60 + Decimal(seconds)


def _not_before(original: ExistingPurchase, stamp: SiteStamp) -> None:
	"""ERPNext refuses a return dated before its original: refuse the WHOLE return before anything moves."""
	if _moment(stamp.posting_date, stamp.posting_time) < _moment(
		original.posting_date, original.posting_time
	):
		raise _refuse(
			"return_not_allowed",
			f"the return is dated {stamp.posting_date} {stamp.posting_time}, before {original.name} "
			f"({original.posting_date} {original.posting_time})",
		)


def _existing_return(docs: list[ExistingPurchase]) -> tuple[str, ExistingPurchase | None, str]:
	"""``proceed`` / ``echo`` / ``in_flight`` / ``reconcile`` for the return document already under this key.

	The rows are not compared here: a return is built by ERPNext from the original, and the read-back proves what it
	moved. Draft-aware and fail-closed, as the other legs."""
	if not docs:
		return "proceed", None, ""
	submitted = [d for d in docs if d.docstatus == 1]
	if len(submitted) == 1 and len(docs) == 1:
		return "echo", submitted[0], ""
	if len(docs) > 1:
		return "reconcile", docs[0], f"{len(docs)} documents carry this key"
	doc = docs[0]
	if doc.docstatus == 2:
		return "reconcile", doc, f"{doc.name} is cancelled; the outcome is unknown, never re-posted"
	if doc.in_flight:
		return "in_flight", doc, ""
	reason = f": {doc.failure}" if doc.failure else ""
	return "reconcile", doc, f"{doc.name} is a Draft that is not in flight and did not submit{reason}"


def _header(work_item: PostingWorkItem, stamp: SiteStamp) -> dict:
	return {
		"set_posting_time": 1,
		"posting_date": stamp.posting_date,
		"posting_time": stamp.posting_time,
		"rt_source_system": work_item.source_system,
		"rt_external_id": work_item.external_id,
	}


# ---------------------------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------------------------


def post_return(
	work_item: PostingWorkItem,
	acker: _Acker,
	store: IdempotencyStore,
	port: PurchaseReturnPort,
	env: tuple[str, UomMap],
) -> str:
	site_tz, _uom_map = env
	body = work_item.purchase_return
	assert body is not None  # parse guarantees the kind's own body
	problem = return_shape_problem(work_item, body)
	if problem:
		raise _refuse("invalid_shape", problem)
	try:
		stamp = posting_stamp(work_item.business_date, body.recorded_at, site_tz)
	except ValueError as exc:
		raise _refuse("invalid_shape", str(exc)) from exc
	if not port.indexes_ready():
		return acker.transient()
	supplier = port.ensure_supplier(body.supplier)
	plan = _plan(work_item, body, port, (supplier, stamp))
	header = _header(work_item, stamp)
	outcome = _post_one(
		work_item, acker, port, (PURCHASE_RECEIPT, plan.receipt, plan.receipt_rows), header, plan
	)
	if isinstance(outcome, str):
		return outcome  # transient, or reconciliation of the receipt return
	ref = outcome
	if plan.invoice is not None:
		debit = _post_one(
			work_item, acker, port, (PURCHASE_INVOICE, plan.invoice, plan.invoice_rows), header, plan
		)
		if isinstance(debit, str):
			return debit
	_record(store, work_item, ref)
	return acker.posted(ref)


def _plan(
	work_item: PostingWorkItem,
	body: PurchaseReturnPosting,
	port: PurchaseReturnPort,
	ctx: tuple[str, SiteStamp],
) -> _Plan:
	"""Resolve the receipt, its returned rows and (when billed) the invoice rows; refuse before anything is written."""
	supplier, stamp = ctx
	source = work_item.source_system
	original = _single_posted(
		port.existing_documents(PURCHASE_RECEIPT, source, body.receipt_external_id),
		f"receipt {body.receipt_external_id}",
		supplier,
	)
	_not_before(original, stamp)
	receipt = original.name
	rows = {row.line_ref: row for row in port.receipt_lines(receipt) if row.line_ref}
	receipt_rows: dict[str, str] = {}
	expected: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
	for line in body.lines:
		row = rows.get(line.receipt_line_ref)
		if row is None:
			raise _refuse("return_not_allowed", f"receipt line {line.receipt_line_ref} is not on {receipt}")
		if row.item_code != line.item_code:
			raise _refuse(
				"return_not_allowed",
				f"receipt line {line.receipt_line_ref} is Item {row.item_code!r}, the return names {line.item_code!r}",
			)
		if row.warehouse is not None and row.warehouse != body.warehouse:
			# ERPNext returns from the original row's warehouse: a different one would move the wrong stock.
			raise _refuse(
				"return_not_allowed",
				f"receipt line {line.receipt_line_ref} was received into {row.warehouse!r}, "
				f"the return names {body.warehouse!r}",
			)
		receipt_rows[row.row_name] = line.quantity
		expected[(line.item_code, body.warehouse)] -= Decimal(line.quantity)
	invoice = None
	invoice_rows: dict[str, str] = {}
	if body.invoice_external_id is not None:
		billed_doc = _single_posted(
			port.existing_documents(PURCHASE_INVOICE, source, body.invoice_external_id),
			f"invoice {body.invoice_external_id}",
			supplier,
		)
		_not_before(billed_doc, stamp)
		invoice = billed_doc.name
		billed = {line.pr_detail: line.row_name for line in port.invoice_lines(invoice) if line.pr_detail}
		for row_name, qty in receipt_rows.items():
			if row_name not in billed:
				raise _refuse("return_not_allowed", f"receipt row {row_name} is not billed on {invoice}")
			invoice_rows[billed[row_name]] = qty
	return _Plan(receipt, invoice, receipt_rows, invoice_rows, dict(expected))


def _post_one(
	work_item: PostingWorkItem,
	acker: _Acker,
	port: PurchaseReturnPort,
	target: tuple[str, str, dict[str, str]],
	header: dict,
	plan: _Plan,
) -> ErpnextDocumentRef | str:
	"""One return document, exactly once: its ref when it is posted and verified, else the ack outcome sent."""
	doctype, against, qty_by_row = target
	key = (work_item.source_system, work_item.external_id)
	action, doc, message = _existing_return(port.existing_documents(doctype, *key))
	if action == "proceed":
		try:
			name = port.submit(port.make_return(doctype, against, qty_by_row, header))
		except PurchaseDuplicateProvenance:
			action, doc, message = _existing_return(port.existing_documents(doctype, *key))
			if action == "proceed":
				return acker.transient()
		else:
			ref = ErpnextDocumentRef(doctype=doctype, name=name)
			acker.created = ref
			return _verified(port, ref, plan, acker, "")
	assert doc is not None
	if action == "in_flight":
		return acker.transient()
	ref = ErpnextDocumentRef(doctype=doctype, name=doc.name)
	if action == "echo" and doc.return_against != against:
		# The ledger and totals alone cannot tell two like originals apart: the return must be against this one.
		action, message = (
			"reconcile",
			f"{doc.name} is a return against {doc.return_against!r}, not {against!r}",
		)
	if action == "reconcile":
		return acker.reconcile(ref, message)
	acker.created = ref  # it exists: an unexpected read-back failure reconciles it, never rejects as unposted
	return _verified(port, ref, plan, acker, " on the existing document")


def return_rows_problem(want: dict[str, str], got: dict[str, str]) -> str | None:
	"""The return goes against exactly the planned original rows, each at the planned quantity."""
	for row in sorted(set(want) | set(got)):
		if row not in got:
			return f"original row {row} is not returned"
		if row not in want:
			return f"original row {row} is returned but not in the intent"
		if Decimal(got[row]) != Decimal(want[row]):
			return f"original row {row} is returned {got[row]}, the intent returns {want[row]}"
	return None


def _verified(
	port: PurchaseReturnPort, ref: ErpnextDocumentRef, plan: _Plan, acker: _Acker, where: str
) -> ErpnextDocumentRef | str:
	want = plan.receipt_rows if ref.doctype == PURCHASE_RECEIPT else plan.invoice_rows
	problem = return_rows_problem(want, port.return_rows(ref.doctype, ref.name))
	if problem:
		return acker.reconcile(ref, f"verification failed{where}: {problem}")
	if ref.doctype == PURCHASE_RECEIPT:
		problem = ledger_qty_problem(plan.expected, port.read_back(PURCHASE_RECEIPT, ref.name))
	else:
		totals = port.invoice_totals(ref.name)
		problem = (
			None
			if Decimal(totals.payable) == Decimal(totals.grand_total)
			else f"the Supplier is credited {totals.payable}, the debit note's grand total is {totals.grand_total}"
		)
	if problem:
		return acker.reconcile(ref, f"verification failed{where}: {problem}")
	return ref
