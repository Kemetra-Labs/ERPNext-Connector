# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1692 — the ``purchase_return`` leg against a fake ERP port (no frappe, no bench).

Covered: the receipt return built from the original by ERPNext (only the returned rows), the debit note when the
receipt was billed, each document exactly once under its own doctype (a retry after the receipt return echoes it
and posts the debit note), the refusals before anything is written, and the read-backs.
"""

from __future__ import annotations

import pytest

from retail_tower_erpnext_connector.connector.posting import contracts as c
from retail_tower_erpnext_connector.connector.posting import purchase_flow as pf
from retail_tower_erpnext_connector.connector.posting import purchase_invoice_flow as pif
from retail_tower_erpnext_connector.connector.posting import purchase_posting as pp
from retail_tower_erpnext_connector.connector.posting import purchase_return_flow as prf

from .test_purchase_contracts import INVOICE, LINE, RECEIPT, WORK, return_wire
from .test_purchase_flow import _CAIRO, _ITEM, _SUPPLIER, _UOMS, _WH, _Client, _Port, _Store

_PR, _PI = "MAT-PRE-2026-00007", "ACC-PINV-2026-00003"
_PR_RET, _PI_RET = "MAT-PRE-RET-2026-00001", "ACC-PINV-RET-2026-00001"
_KEY = f"supplier_return:{WORK}"


def _doc(name, docstatus=1, **kw) -> pf.ExistingPurchase:
	base = {
		"name": name,
		"docstatus": docstatus,
		"supplier": _SUPPLIER,
		"posting_date": "2026-12-03",
		"posting_time": "23:59:59",
		"rows": (),
	}
	base.update(kw)
	return pf.ExistingPurchase(**base)


class _ReturnPort(_Port):
	def __init__(self) -> None:
		super().__init__()
		self.by_key = {
			(pf.PURCHASE_RECEIPT, f"goods_receipt:{RECEIPT}"): [_doc(_PR)],
			(pif.PURCHASE_INVOICE, f"supplier_invoice:{INVOICE}"): [_doc(_PI)],
		}
		self.lines = [pif.ReceiptLine("pr-row-1", LINE, _ITEM)]
		self.billed = [prf.InvoiceLine("pi-row-1", "pr-row-1")]
		self.ledger = [pf.StockLedgerRow(_ITEM, _WH, "-2", "0")]
		self.totals = pif.InvoiceTotals("-19.95", "-19.95")
		self.history = prf.InvoiceReturns("119.70", 1, {"pi-row-1": "12"}, {}, ())
		self.effect = prf.DebitNoteEffect(False, (_PI,))
		self.erpnext_total = "-19.95"
		self.settled: list[str | None] = []
		self.made: list[tuple[str, str, dict, dict]] = []
		self.fail_on: str | None = None
		self.rows_of: dict[str, dict[str, str]] = {
			pf.PURCHASE_RECEIPT: {"pr-row-1": "2"},
			pif.PURCHASE_INVOICE: {"pi-row-1": "2"},
		}

	def existing_documents(self, doctype, source_system, external_id):
		return list(self.by_key.get((doctype, external_id), []))

	def receipt_lines(self, name):
		assert name == _PR
		return list(self.lines)

	def invoice_lines(self, name):
		assert name == _PI
		return list(self.billed)

	def make_return(self, doctype, against, qty_by_row, header):
		self.made.append((doctype, against, dict(qty_by_row), dict(header)))
		self.rows_of[doctype] = dict(qty_by_row)
		return {"doctype": doctype, "is_return": 1, "return_against": against, **header}

	def submit(self, payload):
		doctype = payload["doctype"]
		if self.fail_on == doctype:
			raise pf.PurchaseTransient("lock wait")
		self.submitted.append(payload)
		name = _PR_RET if doctype == pf.PURCHASE_RECEIPT else _PI_RET
		self.by_key[(doctype, _KEY)] = [_doc(name, return_against=payload["return_against"])]
		return name

	def submit_debit_note(self, payload, settle):
		self.settled.append(settle(self.erpnext_total))
		return self.submit(payload)

	def invoice_returns(self, name):
		assert name == _PI
		return self.history

	def debit_note_effect(self, name):
		assert name == _PI_RET
		return self.effect

	def invoice_totals(self, name):
		return self.totals

	def return_rows(self, doctype, name):
		return dict(self.rows_of[doctype])


def _item(invoice: bool = False, mutate=None) -> c.PostingWorkItem:
	wire = return_wire()
	body = wire["purchaseReturn"]
	if invoice:
		body["invoiceExternalId"] = f"supplier_invoice:{INVOICE}"
	if mutate:
		mutate(body)
	return c.PostingWorkItem.from_wire(wire)


def _run(port, item=None, store=None):
	client = _Client()
	outcome = pp.post_purchase_work_item(
		item or _item(), client=client, store=store or _Store(), port=port, site_tz=_CAIRO, uom_map=_UOMS
	)
	return outcome, client


class TestReceiptReturn:
	def test_an_unbilled_return_posts_one_receipt_return_of_the_returned_rows(self):
		port = _ReturnPort()
		outcome, client = _run(port)
		assert outcome == "posted"
		assert client.last["documentRef"] == {"doctype": "Purchase Receipt", "name": _PR_RET}
		((doctype, against, rows, header),) = port.made
		assert (doctype, against, rows) == (pf.PURCHASE_RECEIPT, _PR, {"pr-row-1": "2"})
		assert (header["rt_external_id"], header["posting_date"]) == (_KEY, "2026-12-03")

	def test_a_ledger_that_did_not_move_minus_the_quantity_is_reconciled(self):
		port = _ReturnPort()
		port.ledger = [pf.StockLedgerRow(_ITEM, _WH, "-3", "0")]
		outcome, client = _run(port)
		assert outcome == "reconciliation_required"
		assert "moved -3, expected -2" in client.last["reason"]["message"]

	def test_a_receipt_not_posted_yet_is_transient(self):
		port = _ReturnPort()
		port.by_key.pop((pf.PURCHASE_RECEIPT, f"goods_receipt:{RECEIPT}"))
		assert _run(port)[0] == "failed_transient" and port.made == []

	@pytest.mark.parametrize(
		"docs, lines, why",
		[
			([_doc(_PR, 2)], None, "cancelled"),
			([_doc(_PR, supplier="Other Co")], None, "Other Co"),
			(None, [pif.ReceiptLine("pr-row-1", "another", _ITEM)], "is not on"),
			(None, [pif.ReceiptLine("pr-row-1", LINE, "OTHER")], "OTHER"),
		],
	)
	def test_a_return_that_cannot_go_against_the_receipt_is_refused_before_anything_is_written(
		self, docs, lines, why
	):
		port = _ReturnPort()
		if docs is not None:
			port.by_key[(pf.PURCHASE_RECEIPT, f"goods_receipt:{RECEIPT}")] = docs
		if lines is not None:
			port.lines = lines
		outcome, client = _run(port)
		assert outcome == "permanently_rejected" and port.made == []
		assert client.last["reason"]["message"].startswith("return_not_allowed")
		assert why in client.last["reason"]["message"]

	def test_an_existing_receipt_return_is_echoed_after_a_fresh_read_back(self):
		port = _ReturnPort()
		port.by_key[(pf.PURCHASE_RECEIPT, _KEY)] = [_doc(_PR_RET, return_against=_PR)]
		outcome, client = _run(port)
		assert outcome == "posted" and port.made == []
		assert client.last["documentRef"]["name"] == _PR_RET

	def test_an_existing_return_against_another_receipt_is_reconciled_never_echoed(self):
		port = _ReturnPort()
		port.by_key[(pf.PURCHASE_RECEIPT, _KEY)] = [_doc(_PR_RET, return_against="MAT-PRE-2026-00099")]
		outcome, client = _run(port)
		assert outcome == "reconciliation_required" and port.made == []
		assert "MAT-PRE-2026-00099" in client.last["reason"]["message"]

	@pytest.mark.parametrize(
		"rows, why",
		[
			({"pr-row-9": "2"}, "pr-row-1 is not returned"),
			({"pr-row-1": "1"}, "returned 1, the intent returns 2"),
		],
	)
	def test_an_existing_return_of_other_rows_or_quantities_is_reconciled(self, rows, why):
		port = _ReturnPort()
		port.by_key[(pf.PURCHASE_RECEIPT, _KEY)] = [_doc(_PR_RET, return_against=_PR)]
		port.rows_of[pf.PURCHASE_RECEIPT] = rows
		outcome, client = _run(port)
		assert outcome == "reconciliation_required" and port.made == []
		assert why in client.last["reason"]["message"]

	def test_an_existing_debit_note_of_other_rows_is_reconciled(self):
		port = _ReturnPort()
		port.by_key[(pf.PURCHASE_RECEIPT, _KEY)] = [_doc(_PR_RET, return_against=_PR)]
		port.by_key[(pif.PURCHASE_INVOICE, _KEY)] = [_doc(_PI_RET, return_against=_PI)]
		port.rows_of[pif.PURCHASE_INVOICE] = {"pi-row-1": "3"}
		outcome, client = _run(port, _item(invoice=True))
		assert outcome == "reconciliation_required" and port.made == []
		assert client.last["documentRef"]["name"] == _PI_RET

	def test_a_return_from_another_warehouse_is_refused_before_anything_is_written(self):
		port = _ReturnPort()
		port.lines = [pif.ReceiptLine("pr-row-1", LINE, _ITEM, "Store 2 - RT")]
		outcome, client = _run(port)
		assert outcome == "permanently_rejected" and port.made == []
		assert "Store 2 - RT" in client.last["reason"]["message"]

	@pytest.mark.parametrize("billed", [False, True])
	def test_a_return_dated_before_an_original_is_refused_before_anything_is_written(self, billed):
		port = _ReturnPort()
		key = (pif.PURCHASE_INVOICE, f"supplier_invoice:{INVOICE}") if billed else None
		late = _doc(_PI if billed else _PR, posting_date="2027-01-01")
		port.by_key[key or (pf.PURCHASE_RECEIPT, f"goods_receipt:{RECEIPT}")] = [late]
		outcome, client = _run(port, _item(invoice=billed))
		assert outcome == "permanently_rejected" and port.made == []
		assert "before" in client.last["reason"]["message"]

	@pytest.mark.parametrize(
		"doc, why", [(_doc(_PR_RET, 2), "cancelled"), (_doc(_PR_RET, 0, failure="negative stock"), "Draft")]
	)
	def test_a_cancelled_or_stuck_return_is_reconciled(self, doc, why):
		port = _ReturnPort()
		port.by_key[(pf.PURCHASE_RECEIPT, _KEY)] = [doc]
		outcome, client = _run(port)
		assert outcome == "reconciliation_required" and port.made == []
		assert why in client.last["reason"]["message"]


class TestDebitNote:
	def test_a_billed_return_posts_the_receipt_return_then_the_debit_note(self):
		port = _ReturnPort()
		outcome, client = _run(port, _item(invoice=True))
		assert outcome == "posted"
		assert [(m[0], m[1], m[2]) for m in port.made] == [
			(pf.PURCHASE_RECEIPT, _PR, {"pr-row-1": "2"}),
			(pif.PURCHASE_INVOICE, _PI, {"pi-row-1": "2"}),
		]
		assert client.last["documentRef"]["name"] == _PR_RET

	def test_a_row_not_billed_on_the_invoice_refuses_before_anything_is_written(self):
		port = _ReturnPort()
		port.billed = [prf.InvoiceLine("pi-row-1", "another-row")]
		outcome, client = _run(port, _item(invoice=True))
		assert outcome == "permanently_rejected" and port.made == []
		assert "not billed" in client.last["reason"]["message"]

	def test_a_debit_note_failure_is_transient_and_the_retry_echoes_the_receipt_return(self):
		port = _ReturnPort()
		port.fail_on = pif.PURCHASE_INVOICE
		assert _run(port, _item(invoice=True))[0] == "failed_transient"
		assert [p["doctype"] for p in port.submitted] == [pf.PURCHASE_RECEIPT]
		port.fail_on = None
		assert _run(port, _item(invoice=True))[0] == "posted"
		assert [p["doctype"] for p in port.submitted] == [pf.PURCHASE_RECEIPT, pif.PURCHASE_INVOICE]

	def test_a_debit_note_whose_credit_is_not_its_total_is_reconciled(self):
		port = _ReturnPort()
		port.totals = pif.InvoiceTotals("-19.95", "-17.50")
		outcome, client = _run(port, _item(invoice=True))
		assert outcome == "reconciliation_required"
		assert client.last["documentRef"]["name"] == _PI_RET

	def test_a_debit_note_refused_after_the_goods_left_is_reconciled_never_a_plain_refusal(self):
		port = _ReturnPort()

		def refuse(payload, settle):
			raise pf.PurchaseRefused("closed_period", "the accounts are frozen")

		port.submit_debit_note = refuse
		outcome, client = _run(port, _item(invoice=True))
		assert outcome == "reconciliation_required"
		assert client.last["documentRef"] == {"doctype": "Purchase Receipt", "name": _PR_RET}
		assert "frozen" in client.last["reason"]["message"]

	@pytest.mark.parametrize(
		"error", [pf.PurchaseRefused("supplier_conflict", "another Supplier"), ValueError("another Supplier")]
	)
	def test_a_replay_that_fails_on_the_supplier_after_the_goods_left_is_reconciled(self, error):
		port = _ReturnPort()
		port.by_key[(pf.PURCHASE_RECEIPT, _KEY)] = [_doc(_PR_RET, return_against=_PR)]

		def fail(supplier):
			raise error

		port.ensure_supplier = fail
		outcome, client = _run(port, _item(invoice=True))
		assert outcome == "reconciliation_required"
		assert client.last["documentRef"]["name"] == _PR_RET

	@pytest.mark.parametrize("docstatus", [1, 2], ids=["submitted", "cancelled by hand"])
	def test_a_replay_refused_after_the_goods_left_is_reconciled_on_the_goods_return(self, docstatus):
		port = _ReturnPort()
		port.by_key[(pf.PURCHASE_RECEIPT, _KEY)] = [_doc(_PR_RET, docstatus, return_against=_PR)]
		port.by_key[(pif.PURCHASE_INVOICE, f"supplier_invoice:{INVOICE}")] = [_doc(_PI, 2)]
		outcome, client = _run(port, _item(invoice=True))
		assert outcome == "reconciliation_required" and port.made == []
		assert client.last["documentRef"]["name"] == _PR_RET
		assert "return_not_allowed" in client.last["reason"]["message"]
		assert "cancelled" in client.last["reason"]["message"]


class TestTheReturnComesOffItsInvoice:
	"""RTV-42: the debit note lowers the invoice; when ERPNext keeps it as credit, its ledger row says so."""

	@pytest.mark.parametrize(
		"effect", [(False, (_PI,)), (True, (_PI_RET,))], ids=["off the invoice", "credit"]
	)
	def test_a_ledger_row_that_agrees_with_the_debit_note_is_posted(self, effect):
		port = _ReturnPort()
		port.effect = prf.DebitNoteEffect(*effect)
		assert _run(port, _item(invoice=True))[0] == "posted"

	@pytest.mark.parametrize(
		"effect",
		[(False, (_PI_RET,)), (True, (_PI,)), (False, ("ACC-PINV-OTHER",)), (False, ()), (False, ("", _PI))],
	)
	def test_a_ledger_row_against_the_wrong_document_is_reconciled(self, effect):
		port = _ReturnPort()
		port.effect = prf.DebitNoteEffect(*effect)
		outcome, client = _run(port, _item(invoice=True))
		assert outcome == "reconciliation_required"
		assert client.last["documentRef"]["name"] == _PI_RET

	def test_a_return_of_free_goods_has_no_supplier_ledger_row_and_is_posted(self):
		port = _ReturnPort()
		port.totals = pif.InvoiceTotals("0.0", "0")
		port.effect = prf.DebitNoteEffect(False, ())
		assert _run(port, _item(invoice=True))[0] == "posted"

	@pytest.mark.parametrize(
		"history, erpnext_total, settled",
		[
			(("119.70", 1, {"pi-row-1": "12"}, {}, ()), "-19.95", None),  # a part: as ERPNext computes it
			(("119.71", 1, {"pi-row-1": "2"}, {}, ()), "-119.70", "-119.71"),  # everything, one cent off
			(("119.70", 1, {"pi-row-1": "12.0"}, {"pi-row-1": "10.0"}, ("-9.97",) * 10), "-19.95", "-20.00"),
			# another valued row is still billed
			(("119.70", 2, {"pi-row-1": "2", "pi-row-2": "1"}, {}, ()), "-19.95", None),
			# three free rows beside it: the invoice was accepted within a cent per row
			(("119.74", 4, {"pi-row-1": "2"}, {}, ()), "-119.70", "-119.74"),
			# free rows add no rounding to a note, however many notes there are
			(("119.70", 11, {"pi-row-1": "2"}, {"pi-row-1": "0"}, ("-58.85",)), "-60.62", None),
			# a price change made in ERPNext is not rounding
			(("119.70", 1, {"pi-row-1": "2"}, {}, ("-30.00",)), "-119.70", None),
			(("119.70", 1, {"pi-row-1": "2"}, {}, ("-119.70",)), "-19.95", None),  # nothing is left to settle
		],
	)
	def test_only_the_completing_return_is_settled_and_only_by_rounding_cents(
		self, history, erpnext_total, settled
	):
		port = _ReturnPort()
		port.history = prf.InvoiceReturns(*history)
		port.erpnext_total = erpnext_total
		assert _run(port, _item(invoice=True))[0] == "posted"
		assert port.settled == [settled]


class TestShape:
	def test_an_external_id_that_is_not_the_return_key_is_refused(self):
		wire = return_wire()
		wire["externalId"] = "supplier_return:0192f0aa-0000-7000-8000-0000000000ff"
		_, client = _run(_ReturnPort(), c.PostingWorkItem.from_wire(wire))
		assert client.last["reason"]["message"].startswith("invalid_shape")

	def test_a_receipt_line_returned_twice_is_refused(self):
		def mutate(b):
			second = dict(b["lines"][0])
			second["lineRef"] = "0192f0aa-0000-7000-8000-0000000000aa"
			b["lines"].append(second)

		_, client = _run(_ReturnPort(), _item(mutate=mutate))
		assert "returned twice" in client.last["reason"]["message"]
