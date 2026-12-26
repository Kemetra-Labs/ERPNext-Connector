# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1692 — the ``purchase_invoice`` leg against a fake ERP port (no frappe, no bench).

Covered: both bases (billing posted receipts row by row, and a direct invoice that receives too), the Input VAT row
only for a VAT-registered tenant, ERPNext's own grand total checked against the supplier total before submit, the
receipt links (not posted yet is transient; cancelled, another supplier or an unknown row refuses), exactly-once by
provenance and the payable read-back. The real-ERPNext figures are proven by the bench test.
"""

from __future__ import annotations

import pytest

from retail_tower_erpnext_connector.connector.posting import contracts as c
from retail_tower_erpnext_connector.connector.posting import purchase_flow as pf
from retail_tower_erpnext_connector.connector.posting import purchase_invoice_flow as pif
from retail_tower_erpnext_connector.connector.posting import purchase_posting as pp

from .test_purchase_contracts import INVOICE, LINE, RECEIPT, invoice_wire
from .test_purchase_flow import _CAIRO, _ITEM, _SUPPLIER, _UOMS, _WH, _Client, _Port, _Store

_PR = "MAT-PRE-2026-00007"
_PI = "ACC-PINV-2026-00003"
_TAX = (
	"RT VAT 14% purchase",
	[{"charge_type": "On Net Total", "account_head": "Input VAT 14% - RT", "rate": 14}],
)


class _InvoicePort(_Port):
	def __init__(self) -> None:
		super().__init__()
		self.registered = True
		self.tax = _TAX
		self.grand_total = "119.70"
		self.totals = pif.InvoiceTotals("119.70", "119.70")
		self.receipts = [_doc(_PR, 1, doctype="receipt")]
		self.lines = [pif.ReceiptLine("row-1", LINE, _ITEM)]
		self.invoices: list[pf.ExistingPurchase] = []
		self.check_result: str | None = None
		self.ledger = [pf.StockLedgerRow(_ITEM, _WH, "12", "8.75")]

	def existing_documents(self, doctype, source_system, external_id):
		if doctype == pf.PURCHASE_RECEIPT:
			return list(self.receipts)
		assert doctype == pif.PURCHASE_INVOICE
		return list(self.invoices)

	def vat_registered(self):
		return self.registered

	def purchase_tax_rows(self):
		return self.tax

	def receipt_lines(self, name):
		assert name == _PR
		return list(self.lines)

	def submit_checked(self, payload, check, settle_to=None):
		self.settled_to = settle_to
		if self.submit_error is not None:
			self.invoices = self.docs_after_duplicate
			raise self.submit_error
		self.check_result = check(self.grand_total)
		if self.check_result:
			raise pf.PurchaseRefused("total_mismatch", self.check_result)
		self.submitted.append(payload)
		return _PI

	def invoice_totals(self, name):
		return self.totals


def _doc(name, docstatus, *, doctype="invoice", **kw) -> pf.ExistingPurchase:
	base = {
		"name": name,
		"docstatus": docstatus,
		"supplier": _SUPPLIER,
		"posting_date": "2026-12-03",
		"posting_time": "23:59:59",
		"rows": (pf.PurchaseRow(_ITEM, "12", "8.75", _WH),),
	}
	base.update(kw)
	return pf.ExistingPurchase(**base)


def _item(basis="receipts", mutate=None) -> c.PostingWorkItem:
	wire = invoice_wire(basis)
	if mutate:
		mutate(wire["purchaseInvoice"])
	return c.PostingWorkItem.from_wire(wire)


def _run(port, item=None, store=None):
	client = _Client()
	store = store or _Store()
	outcome = pp.post_purchase_work_item(
		item or _item(), client=client, store=store, port=port, site_tz=_CAIRO, uom_map=_UOMS
	)
	return outcome, client, store


class TestReceiptsBasis:
	def test_bills_the_posted_receipt_row_by_row_with_the_vat_row_and_acks_posted(self):
		port = _InvoicePort()
		outcome, client, store = _run(port)
		assert outcome == "posted"
		assert client.last["documentRef"] == {"doctype": "Purchase Invoice", "name": _PI}
		(doc,) = port.submitted
		assert (doc["update_stock"], doc["bill_no"], doc["due_date"]) == (0, "INV-778", "2027-01-03")
		assert (doc["posting_date"], doc["posting_time"]) == ("2026-12-03", "23:59:59.000000")
		assert doc["taxes_and_charges"] == "RT VAT 14% purchase" and doc["taxes"] == _TAX[1]
		assert (doc["rt_source_system"], doc["rt_external_id"]) == (
			"retail-tower",
			f"supplier_invoice:{INVOICE}",
		)
		assert "set_warehouse" not in doc
		(row,) = doc["items"]
		assert (row["purchase_receipt"], row["pr_detail"], row["rate"], row["qty"]) == (
			_PR,
			"row-1",
			"8.75",
			"12",
		)
		assert "warehouse" not in row
		assert port.check_result is None
		assert store.recorded

	def test_without_vat_the_invoice_carries_no_tax_row(self):
		def mutate(b):
			b["vatApplies"] = False
			b["supplierTotal"] = "105.00"

		port = _InvoicePort()
		port.grand_total = "105"
		port.totals = pif.InvoiceTotals("105", "105")
		port.registered = False  # not consulted when VAT does not apply
		outcome, _, _ = _run(port, _item(mutate=mutate))
		assert outcome == "posted"
		assert (port.submitted[0]["taxes"], port.submitted[0]["taxes_and_charges"]) == ([], "")

	def test_a_receipt_not_posted_yet_is_transient(self):
		port = _InvoicePort()
		port.receipts = []
		outcome, _, _ = _run(port)
		assert outcome == "failed_transient" and port.submitted == []

	def test_a_receipt_still_a_draft_is_transient(self):
		port = _InvoicePort()
		port.receipts = [_doc(_PR, 0)]
		assert _run(port)[0] == "failed_transient"

	@pytest.mark.parametrize(
		"receipts, lines, why",
		[
			([_doc(_PR, 2)], None, "cancelled"),
			([_doc(_PR, 1, supplier="Other Co")], None, "Other Co"),
			(None, [pif.ReceiptLine("row-1", "another-line", _ITEM)], "not a line of the receipts"),
			(None, [pif.ReceiptLine("row-1", LINE, "OTHER-ITEM")], "OTHER-ITEM"),
		],
	)
	def test_a_receipt_that_cannot_be_billed_refuses_the_invoice(self, receipts, lines, why):
		port = _InvoicePort()
		if receipts is not None:
			port.receipts = receipts
		if lines is not None:
			port.lines = lines
		outcome, client, _ = _run(port)
		assert outcome == "permanently_rejected" and port.submitted == []
		assert client.last["reason"]["message"].startswith("receipt_not_billable")
		assert why in client.last["reason"]["message"]

	def test_a_line_on_two_named_receipts_is_refused_never_last_wins(self):
		class _TwoReceipts(_InvoicePort):
			def existing_documents(self, doctype, source_system, external_id):
				if doctype == pf.PURCHASE_RECEIPT:
					name = _PR if external_id.endswith(RECEIPT) else "MAT-PRE-2026-00008"
					return [_doc(name, 1)]
				return list(self.invoices)

			def receipt_lines(self, name):
				return [pif.ReceiptLine(f"{name}-row-1", LINE, _ITEM)]

		def mutate(b):
			b["againstReceipts"].append("goods_receipt:0192f0aa-0000-7000-8000-0000000000bb")

		port = _TwoReceipts()
		outcome, client, _ = _run(port, _item(mutate=mutate))
		assert outcome == "permanently_rejected" and port.submitted == []
		assert "is on both" in client.last["reason"]["message"]


class TestDirectBasis:
	def test_receives_and_bills_in_one_document_and_reads_the_ledger_back(self):
		port = _InvoicePort()
		port.receipts = []  # never consulted
		outcome, _, _ = _run(port, _item("direct"))
		assert outcome == "posted"
		(doc,) = port.submitted
		assert (doc["update_stock"], doc["set_warehouse"]) == (1, _WH)
		assert doc["items"][0]["warehouse"] == _WH and "purchase_receipt" not in doc["items"][0]

	def test_a_direct_invoice_whose_ledger_differs_is_reconciled(self):
		port = _InvoicePort()
		port.ledger = [pf.StockLedgerRow(_ITEM, _WH, "12", "10.00")]
		outcome, _, _ = _run(port, _item("direct"))
		assert outcome == "reconciliation_required"

	def test_a_bad_warehouse_refuses_a_direct_invoice(self):
		port = _InvoicePort()
		port.wh_problem = "is a group"
		outcome, client, _ = _run(port, _item("direct"))
		assert outcome == "permanently_rejected"
		assert client.last["reason"]["message"].startswith("unmapped_bucket")


class TestVatAndTotals:
	def test_vat_for_a_tenant_that_is_not_registered_is_refused(self):
		port = _InvoicePort()
		port.registered = False
		outcome, client, _ = _run(port)
		assert outcome == "permanently_rejected"
		assert client.last["reason"]["message"].startswith("vat_not_registered")

	def test_a_site_without_the_purchase_template_pauses(self):
		port = _InvoicePort()
		port.tax = None
		assert _run(port)[0] == "failed_transient"

	@pytest.mark.parametrize("grand_total", ["119.71", "119.69", "119.70"])
	def test_erpnext_total_within_a_cent_per_line_posts_settled_to_the_supplier_total(self, grand_total):
		port = _InvoicePort()
		port.grand_total = grand_total
		assert _run(port)[0] == "posted"
		assert (
			port.settled_to == "119.70"
		)  # the invoice owes the supplier's stated total (owner decision, option A)

	def test_a_posted_total_that_is_not_the_supplier_total_is_reconciled(self):
		port = _InvoicePort()
		port.totals = pif.InvoiceTotals("119.69", "119.69")
		outcome, client, _ = _run(port)
		assert outcome == "reconciliation_required"
		assert "supplier total is 119.70" in client.last["reason"]["message"]

	def test_erpnext_total_beyond_the_tolerance_is_refused_before_submit(self):
		port = _InvoicePort()
		port.grand_total = "119.72"
		outcome, client, _ = _run(port)
		assert outcome == "permanently_rejected" and port.submitted == []
		assert client.last["reason"]["message"].startswith("total_mismatch")

	def test_the_tolerance_grows_with_the_lines(self):
		assert pif.total_problem("100.03", "100.00", 3) is None
		assert pif.total_problem("100.04", "100.00", 3) is not None

	def test_a_payable_that_is_not_the_grand_total_is_reconciled(self):
		port = _InvoicePort()
		port.totals = pif.InvoiceTotals("119.70", "105.00")
		outcome, client, _ = _run(port)
		assert outcome == "reconciliation_required"
		assert "credited 105.00" in client.last["reason"]["message"]


class TestShapeAndExactlyOnce:
	def test_an_external_id_that_is_not_the_invoice_key_is_refused(self):
		wire = invoice_wire()
		wire["externalId"] = "supplier_invoice:0192f0aa-0000-7000-8000-0000000000ff"
		outcome, client, _ = _run(_InvoicePort(), c.PostingWorkItem.from_wire(wire))
		assert outcome == "permanently_rejected"
		assert client.last["reason"]["message"].startswith("invalid_shape")

	def test_a_receipt_line_billed_twice_is_refused(self):
		def mutate(b):
			second = dict(b["lines"][0])
			second["lineRef"] = "0192f0aa-0000-7000-8000-0000000000aa"
			b["lines"].append(second)

		outcome, client, _ = _run(_InvoicePort(), _item(mutate=mutate))
		assert outcome == "permanently_rejected"
		assert "billed twice" in client.last["reason"]["message"]

	def test_a_matching_submitted_invoice_is_echoed_after_reading_its_totals(self):
		port = _InvoicePort()
		port.invoices = [_doc(_PI, 1)]  # its rows carry the receipt's warehouse: not compared for an invoice
		outcome, client, _ = _run(port)
		assert outcome == "posted" and port.submitted == []
		assert client.last["documentRef"]["name"] == _PI

	def test_a_different_existing_invoice_is_reconciled(self):
		port = _InvoicePort()
		port.invoices = [_doc(_PI, 1, rows=(pf.PurchaseRow(_ITEM, "12", "9.00", _WH),))]
		assert _run(port)[0] == "reconciliation_required"

	def test_a_duplicate_key_race_reclassifies_and_echoes(self):
		port = _InvoicePort()
		port.submit_error = pf.PurchaseDuplicateProvenance("unique_rt_pi_provenance")
		port.docs_after_duplicate = [_doc(_PI, 1)]
		assert _run(port)[0] == "posted"


def _older(body) -> None:
	"""RTV-127: the only billed receipt is from before the books start, so ERPNext never had it."""
	body["supplierInvoiceDate"] = "2026-10-20"
	body["dueDate"] = "2026-11-20"
	body.pop("againstReceipts", None)
	for line in body["lines"]:
		line["receiptLineRef"] = None


class TestAnOlderReceipt:
	def test_bills_no_receipt_and_keeps_the_suppliers_date(self):
		port = _InvoicePort()
		outcome, _, _ = _run(port, _item(mutate=_older))
		assert outcome == "posted"
		(doc,) = port.submitted
		assert (doc["posting_date"], doc["bill_date"]) == ("2026-12-03", "2026-10-20")
		# Already overdue on the day it posts, which ERPNext would refuse as a due date.
		assert doc["due_date"] == "2026-12-03"
		assert doc["update_stock"] == 0
		assert "purchase_receipt" not in doc["items"][0] and "pr_detail" not in doc["items"][0]

	def test_a_missing_receipt_line_is_still_refused_without_the_date(self):
		def mutate(body):
			body["lines"][0]["receiptLineRef"] = None

		with pytest.raises(ValueError, match="receiptLineRef"):
			_item(mutate=mutate)
