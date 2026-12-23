# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1692 bench evidence: a Retail Tower goods receipt on a REAL ERPNext v16 site.

The unit tests (``tests/posting/test_purchase_flow.py``) prove every branch of the leg against a fake port. This
module runs the leg with the real :class:`FrappePurchasePort`, so ERPNext itself writes the documents:

* the Supplier is mirrored by ``rt_supplier_ref`` (created once, reused on the second run);
* one submitted Purchase Receipt into the store warehouse, at the business date;
* its Stock Ledger Entry adds the quantity at an ``incoming_rate`` equal to the Retail Tower unit cost, and the
  stock value grows by quantity x cost: the FIFO layer a later sale's COGS is taken from;
* a replay of the same work item echoes the same document and creates nothing;
* a supplier invoice billing that receipt with VAT (the tenant switched on by ``ensure_vat``) posts one Purchase
  Invoice linked row by row to the receipt, with ERPNext's Input VAT 14% row, and credits the Supplier with the
  supplier's total (net plus 14%);
* a cash supplier payment allocated to that invoice posts one Payment Entry (Pay) from the Mode of Payment Cash
  account and leaves the invoice with nothing outstanding;
* a return of 2 of the 12 billed units posts a Purchase Receipt return (minus 2 at the warehouse) and a debit note
  against the invoice, both built by ERPNext's own ``make_return_doc``;
* that debit note lowers what the invoice owes (RTV-42), also after a part payment; a return of a paid invoice stays
  supplier credit; an invoice returned in full, at once or in parts, owes nothing to the cent;
* the supplier balance reader (RTV-42) reports exactly those figures, and a payment that uses the credit leaves
  both the credit and the supplier's ledger at zero.

Isolation as in ``test_rt1285_stock_ledger_db``: the test transaction with ``frappe.db.commit`` patched to a no-op,
rolled back in cleanup. Runs only on a bench (``bench --site <site> run-tests``); without a connected site it skips.
"""

import unittest
from dataclasses import replace
from decimal import Decimal
from unittest import mock

try:
	import frappe
except ImportError:  # the frappe-free unit-test environment
	frappe = None

ITEM = "RT1692-TEA"
SUPPLIER_REF = "0d169200-0000-7000-8000-000000000006"
RECEIPT_REF = "0d169200-0000-7000-8000-000000000002"
INVOICE_REF = "0d169200-0000-7000-8000-000000000003"
PAYMENT_REF = "0d169200-0000-7000-8000-00000000000c"
RETURN_REF = "0d169200-0000-7000-8000-00000000000d"
LINE_REF = "0d169200-0000-7000-8000-000000000004"


def _connected_site() -> bool:
	return frappe is not None and bool(getattr(getattr(frappe, "local", None), "site", None))


class _Client:
	def __init__(self):
		self.acks = []

	def ack_outcome(self, ref, request, idempotency_key=None):
		self.acks.append(request.to_wire())


class _Store:
	def __init__(self):
		self.recorded = {}

	def get_document_ref(self, key):
		return self.recorded.get(key)

	def record_posted(self, key, ref):
		self.recorded[key] = ref


class TestPurchaseReceiptOnBench(unittest.TestCase):
	def setUp(self):
		if not _connected_site():
			self.skipTest("needs a bench site with the app installed (bench run-tests)")
		from retail_tower_erpnext_connector.provisioner import site_ops
		from retail_tower_erpnext_connector.tests.bench_support import ensure_fiscal_year
		from retail_tower_erpnext_connector.tests.test_provisioner_site_ops_db import WIZARD_ARGS

		if not site_ops.inspect()["setup_complete"]:
			site_ops.setup_wizard(WIZARD_ARGS)  # not undoable: only on a site that is not set up yet
		companies = frappe.get_all("Company", pluck="name")
		if len(companies) != 1:
			self.skipTest("the site does not have exactly one Company")
		self.company = companies[0]
		self.addCleanup(frappe.clear_cache)
		self.addCleanup(frappe.db.rollback)
		patcher = mock.patch.object(frappe.db, "commit", lambda *args, **kwargs: None)
		patcher.start()
		self.addCleanup(patcher.stop)
		ensure_fiscal_year(2026)
		self.warehouse = frappe.get_all(
			"Warehouse",
			filters={"company": self.company, "is_group": 0},
			pluck="name",
			order_by="name asc",
			limit=1,
		)[0]
		if not frappe.db.exists("Item", ITEM):
			frappe.get_doc(
				{
					"doctype": "Item",
					"item_code": ITEM,
					"item_name": ITEM,
					"item_group": frappe.db.get_value(
						"Item Group", {"is_group": 0}, "name", order_by="name asc"
					),
					"stock_uom": "Nos",
					"is_stock_item": 1,
					"is_purchase_item": 1,
				}
			).insert(ignore_permissions=True, set_name=ITEM)

	def _work_item(self):
		from retail_tower_erpnext_connector.connector.posting import contracts as c

		currency = frappe.db.get_value("Company", self.company, "default_currency")
		return c.PostingWorkItem.from_wire(
			{
				"workItemRef": "0d169200-0000-7000-8000-000000000001",
				"kind": "purchase_receipt",
				"sourceSystem": "rt1692-bench-test",
				"externalId": f"goods_receipt:{RECEIPT_REF}",
				"payloadHash": "b" * 64,
				"businessDate": "2026-12-03",
				"itemCursor": "c-1",
				"purchaseReceipt": {
					"receiptRef": RECEIPT_REF,
					"storeId": "0d169200-0000-7000-8000-000000000005",
					"supplier": {
						"supplierRef": SUPPLIER_REF,
						"name": "RT1692 Bench Supplier",
						"taxRegistrationNumber": "100200300",
					},
					"recordedAt": "2026-12-03T10:00:00Z",
					"supplierDeliveryNote": "DN-1692",
					"currencyCode": currency,
					"warehouseRef": {"doctype": "Warehouse", "name": self.warehouse},
					"lines": [
						{
							"lineRef": LINE_REF,
							"erpnextItemRef": {"doctype": "Item", "name": ITEM},
							"quantity": "12",
							"unit": "Nos",
							"unitCost": "8.75",
						}
					],
				},
			}
		)

	def _invoice_item(self, supplier_total="119.70"):
		from retail_tower_erpnext_connector.connector.posting import contracts as c

		receipt = self._work_item().purchase_receipt
		return c.PostingWorkItem.from_wire(
			{
				"workItemRef": "0d169200-0000-7000-8000-000000000009",
				"kind": "purchase_invoice",
				"sourceSystem": "rt1692-bench-test",
				"externalId": f"supplier_invoice:{INVOICE_REF}",
				"payloadHash": "c" * 64,
				"businessDate": "2026-12-03",
				"itemCursor": "c-2",
				"purchaseInvoice": {
					"invoiceRef": INVOICE_REF,
					"basis": "receipts",
					"supplier": {
						"supplierRef": SUPPLIER_REF,
						"name": "RT1692 Bench Supplier",
						"taxRegistrationNumber": "100200300",
					},
					"supplierInvoiceNumber": "INV-1692",
					"dueDate": "2027-01-03",
					"recordedAt": "2026-12-03T11:00:00Z",
					"currencyCode": receipt.currency_code,
					"vatApplies": True,
					"supplierTotal": supplier_total,
					"againstReceipts": [f"goods_receipt:{RECEIPT_REF}"],
					"lines": [
						{
							"lineRef": "0d169200-0000-7000-8000-00000000000a",
							"receiptLineRef": LINE_REF,
							"erpnextItemRef": {"doctype": "Item", "name": ITEM},
							"quantity": "12",
							"unit": "Nos",
							"unitCost": "8.75",
						}
					],
				},
			}
		)

	def test_an_invoice_a_cent_off_erpnext_owes_the_supplier_total_and_books_the_cent_to_round_off(self):
		from retail_tower_erpnext_connector.provisioner import site_ops

		site_ops.ensure_vat({"company": self.company, "registered": True})
		store = _Store()
		self.assertEqual(self._post(store)[0], "posted")
		outcome, ack = self._post(store, self._invoice_item("119.71"))  # ERPNext computes 119.70
		self.assertEqual(outcome, "posted", ack)
		invoice = frappe.get_doc("Purchase Invoice", ack["documentRef"]["name"])
		round_off = frappe.db.get_value("Company", self.company, "round_off_account")
		rows = [(t.charge_type, t.account_head, Decimal(str(t.tax_amount))) for t in invoice.taxes]
		print(f"RT-1692 bench PI settled: grand_total={invoice.grand_total} taxes={rows}")
		self.assertEqual(Decimal(str(invoice.grand_total)), Decimal("119.71"))
		self.assertIn(("Actual", round_off, Decimal("0.01")), rows)

	def _post(self, store, item=None):
		from retail_tower_erpnext_connector.connector.posting.frappe_purchase_port import FrappePurchasePort
		from retail_tower_erpnext_connector.connector.posting.purchase_posting import post_purchase_work_item
		from retail_tower_erpnext_connector.connector.posting.uom import UomMap

		client = _Client()
		outcome = post_purchase_work_item(
			item or self._work_item(),
			client=client,
			store=store,
			port=FrappePurchasePort(),
			site_tz=frappe.utils.get_system_timezone(),
			uom_map=UomMap({"Nos": "Nos"}),
		)
		return outcome, client.acks[-1]

	def test_a_goods_receipt_posts_a_fifo_layer_at_the_unit_cost_exactly_once(self):
		store = _Store()
		outcome, ack = self._post(store)
		self.assertEqual(outcome, "posted", ack)
		name = ack["documentRef"]["name"]
		doc = frappe.get_doc("Purchase Receipt", name)
		self.assertEqual((doc.docstatus, str(doc.posting_date)), (1, "2026-12-03"))
		self.assertEqual(frappe.db.get_value("Supplier", doc.supplier, "rt_supplier_ref"), SUPPLIER_REF)
		self.assertEqual(frappe.db.get_value("Supplier", doc.supplier, "tax_id"), "100200300")
		self.assertEqual(doc.items[0].rt_line_ref, "0d169200-0000-7000-8000-000000000004")

		(sle,) = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_type": "Purchase Receipt", "voucher_no": name, "is_cancelled": 0},
			fields=["warehouse", "actual_qty", "incoming_rate", "stock_value_difference"],
		)
		print(f"RT-1692 bench SLE: {sle}")
		self.assertEqual(sle["warehouse"], self.warehouse)
		self.assertEqual(Decimal(str(sle["actual_qty"])), Decimal("12"))
		self.assertEqual(Decimal(str(sle["incoming_rate"])), Decimal("8.75"))
		self.assertEqual(Decimal(str(sle["stock_value_difference"])), Decimal("105"))

		# A replay (crash window, second worker) echoes the same document and creates nothing new.
		again, ack2 = self._post(_Store())
		self.assertEqual((again, ack2["documentRef"]["name"]), ("posted", name))
		self.assertEqual(
			frappe.db.count("Supplier", {"rt_supplier_ref": SUPPLIER_REF}),
			1,
		)
		self.assertEqual(
			frappe.db.count(
				"Purchase Receipt",
				{"rt_source_system": "rt1692-bench-test", "rt_external_id": f"goods_receipt:{RECEIPT_REF}"},
			),
			1,
		)

	def test_an_invoice_bills_the_receipt_with_input_vat_and_a_cash_payment_settles_it(self):
		from retail_tower_erpnext_connector.provisioner import site_ops

		site_ops.ensure_vat({"company": self.company, "registered": True})
		store = _Store()
		outcome, ack = self._post(store)
		self.assertEqual(outcome, "posted", ack)
		receipt = ack["documentRef"]["name"]

		outcome, ack = self._post(store, self._invoice_item())
		self.assertEqual(outcome, "posted", ack)
		invoice = frappe.get_doc("Purchase Invoice", ack["documentRef"]["name"])
		print(
			f"RT-1692 bench PI: grand_total={invoice.grand_total} taxes={[t.tax_amount for t in invoice.taxes]}"
		)
		self.assertEqual((invoice.docstatus, invoice.update_stock, invoice.bill_no), (1, 0, "INV-1692"))
		(row,) = invoice.items
		self.assertEqual(row.purchase_receipt, receipt)
		self.assertEqual(Decimal(str(row.rate)), Decimal("8.75"))
		(tax,) = invoice.taxes
		self.assertEqual(Decimal(str(tax.tax_amount)), Decimal("14.70"))
		self.assertEqual(Decimal(str(invoice.grand_total)), Decimal("119.70"))
		payable = sum(
			Decimal(str(e["credit"])) - Decimal(str(e["debit"]))
			for e in frappe.get_all(
				"GL Entry",
				filters={"voucher_no": invoice.name, "party_type": "Supplier", "is_cancelled": 0},
				fields=["credit", "debit"],
			)
		)
		self.assertEqual(payable, Decimal("119.70"))

		self._ensure_cash_account()
		outcome, ack = self._post(store, self._payment_item())
		self.assertEqual(outcome, "posted", ack)
		payment = frappe.get_doc("Payment Entry", ack["documentRef"]["name"])
		self.assertEqual(
			(payment.docstatus, payment.payment_type, payment.party), (1, "Pay", invoice.supplier)
		)
		self.assertEqual(Decimal(str(payment.paid_amount)), Decimal("119.70"))
		self.assertEqual(
			Decimal(str(frappe.db.get_value("Purchase Invoice", invoice.name, "outstanding_amount"))), 0
		)

	def _ensure_cash_account(self):
		mop = frappe.get_doc("Mode of Payment", "Cash")
		if not any(row.company == self.company for row in mop.accounts):
			cash = frappe.db.get_value(
				"Company", self.company, "default_cash_account"
			) or frappe.db.get_value(
				"Account", {"company": self.company, "account_type": "Cash", "is_group": 0}
			)
			mop.append("accounts", {"company": self.company, "default_account": cash})
			mop.save(ignore_permissions=True)

	def _payment_item(self, amount="119.70"):
		from retail_tower_erpnext_connector.connector.posting import contracts as c

		currency = frappe.db.get_value("Company", self.company, "default_currency")
		return c.PostingWorkItem.from_wire(
			{
				"workItemRef": "0d169200-0000-7000-8000-00000000000b",
				"kind": "supplier_payment",
				"sourceSystem": "rt1692-bench-test",
				"externalId": f"supplier_payment:{PAYMENT_REF}",
				"payloadHash": "d" * 64,
				"businessDate": "2026-12-03",
				"itemCursor": "c-3",
				"supplierPayment": {
					"paymentRef": PAYMENT_REF,
					"supplier": {
						"supplierRef": SUPPLIER_REF,
						"name": "RT1692 Bench Supplier",
						"taxRegistrationNumber": "100200300",
					},
					"method": "cash",
					"storeId": "0d169200-0000-7000-8000-000000000005",
					"reference": None,
					"recordedAt": "2026-12-03T12:00:00Z",
					"currencyCode": currency,
					"amount": amount,
					"allocations": [
						{"invoiceExternalId": f"supplier_invoice:{INVOICE_REF}", "amount": amount}
					],
				},
			}
		)

	def _return_item(self, quantity="2", return_ref=RETURN_REF):
		from retail_tower_erpnext_connector.connector.posting import contracts as c

		return c.PostingWorkItem.from_wire(
			{
				"workItemRef": "0d169200-0000-7000-8000-00000000000e",
				"kind": "purchase_return",
				"sourceSystem": "rt1692-bench-test",
				"externalId": f"supplier_return:{return_ref}",
				"payloadHash": "e" * 64,
				"businessDate": "2026-12-03",
				"itemCursor": "c-4",
				"purchaseReturn": {
					"returnRef": return_ref,
					"storeId": "0d169200-0000-7000-8000-000000000005",
					"supplier": {
						"supplierRef": SUPPLIER_REF,
						"name": "RT1692 Bench Supplier",
						"taxRegistrationNumber": "100200300",
					},
					"recordedAt": "2026-12-03T13:00:00Z",
					"reason": "damaged",
					"receiptExternalId": f"goods_receipt:{RECEIPT_REF}",
					"invoiceExternalId": f"supplier_invoice:{INVOICE_REF}",
					"warehouseRef": {"doctype": "Warehouse", "name": self.warehouse},
					"lines": [
						{
							"lineRef": "0d169200-0000-7000-8000-00000000000f",
							"receiptLineRef": LINE_REF,
							"erpnextItemRef": {"doctype": "Item", "name": ITEM},
							"quantity": quantity,
							"unit": "Nos",
						}
					],
				},
			}
		)

	def _billed(self, supplier_total="119.70", free=False):
		"""The receipt and its VAT invoice, posted; ``free`` for goods at cost 0."""
		from retail_tower_erpnext_connector.provisioner import site_ops

		site_ops.ensure_vat({"company": self.company, "registered": True})
		self._ensure_cash_account()
		store = _Store()
		receipt, invoice = self._work_item(), self._invoice_item("0.00" if free else supplier_total)
		if free:
			(line,), (billed,) = receipt.purchase_receipt.lines, invoice.purchase_invoice.lines
			receipt = replace(
				receipt,
				purchase_receipt=replace(receipt.purchase_receipt, lines=(replace(line, unit_cost="0"),)),
			)
			invoice = replace(
				invoice,
				purchase_invoice=replace(invoice.purchase_invoice, lines=(replace(billed, unit_cost="0"),)),
			)
		for item in (receipt, invoice):
			outcome, ack = self._post(store, item)
			self.assertEqual(outcome, "posted", ack)
		return store

	def _owed(self):
		return Decimal(
			str(
				frappe.db.get_value(
					"Purchase Invoice",
					{"rt_external_id": f"supplier_invoice:{INVOICE_REF}", "docstatus": 1},
					"outstanding_amount",
				)
			)
		)

	def _return(self, quantity="2", return_ref=RETURN_REF):
		"""Post one return and read its debit note back."""
		outcome, ack = self._post(_Store(), self._return_item(quantity, return_ref))
		self.assertEqual(outcome, "posted", ack)
		(note,) = frappe.get_all(
			"Purchase Invoice",
			filters={"rt_external_id": f"supplier_return:{return_ref}", "docstatus": 1},
			fields=["name", "grand_total", "outstanding_amount"],
		)
		return Decimal(str(note["grand_total"])), Decimal(str(note["outstanding_amount"]))

	def test_a_return_lowers_what_the_invoice_owes_and_the_old_total_is_refused(self):
		store = self._billed()
		self.assertEqual(self._return(), (Decimal("-19.95"), Decimal(0)))
		self.assertEqual(self._owed(), Decimal("99.75"))
		outcome, ack = self._post(store, self._payment_item("119.70"))
		self.assertEqual(outcome, "permanently_rejected", ack)
		self.assertIn("over_allocated", ack["reason"]["message"])
		self.assertEqual(self._post(store, self._payment_item("99.75"))[0], "posted")
		self.assertEqual(self._owed(), 0)
		self._return()  # a replay after the balance moved echoes the same debit note
		self.assertEqual(self._owed(), 0)

	def test_a_return_after_a_part_payment_still_lowers_the_invoice(self):
		store = self._billed()
		self.assertEqual(self._post(store, self._payment_item("50.00"))[0], "posted")
		self.assertEqual(self._return(), (Decimal("-19.95"), Decimal(0)))
		self.assertEqual(self._owed(), Decimal("49.75"))

	def test_a_return_larger_than_the_debt_stays_supplier_credit_in_full(self):
		store = self._billed()
		self.assertEqual(self._post(store, self._payment_item("110.00"))[0], "posted")
		self.assertEqual(self._return(), (Decimal("-19.95"), Decimal("-19.95")))
		self.assertEqual(self._owed(), Decimal("9.70"))

	def _return_in_parts(self, supplier_total, quantities):
		self._billed(supplier_total)
		notes = [
			self._return(quantity, f"0d169200-0000-7000-8000-0000000001{i:02d}")
			for i, quantity in enumerate(quantities)
		]
		print(f"RTV-42 bench: {supplier_total} returned as {quantities}: {notes}")
		self.assertEqual(self._owed(), 0)
		self.assertEqual({outstanding for _, outstanding in notes}, {Decimal(0)})
		self.assertEqual(sum(total for total, _ in notes), -Decimal(supplier_total))

	def test_a_debit_note_erpnext_refuses_leaves_the_goods_return_and_asks_for_reconciliation(self):
		from retail_tower_erpnext_connector.connector.posting.frappe_purchase_port import FrappePurchasePort

		self._billed()
		real = FrappePurchasePort.submit_debit_note

		def broken(port, payload, settle):
			return real(port, {**payload, "credit_to": "RTV42 no such account"}, settle)

		with mock.patch.object(FrappePurchasePort, "submit_debit_note", broken):
			outcome, ack = self._post(_Store(), self._return_item())
		self.assertEqual(outcome, "reconciliation_required", ack)
		self.assertEqual(ack["documentRef"]["doctype"], "Purchase Receipt")
		self.assertEqual(frappe.db.get_value("Purchase Receipt", ack["documentRef"]["name"], "docstatus"), 1)
		self.assertFalse(
			frappe.db.exists("Purchase Invoice", {"rt_external_id": f"supplier_return:{RETURN_REF}"})
		)
		self.assertEqual(self._owed(), Decimal("119.70"))

	def test_twelve_returns_of_one_unit_leave_no_cents_owed(self):
		self._return_in_parts("119.70", ["1"] * 12)

	def test_an_invoice_a_cent_above_erpnext_returned_in_parts_owes_nothing(self):
		self._return_in_parts("119.71", ["2", "3", "7"])

	def test_an_invoice_a_cent_below_erpnext_returned_at_once_owes_nothing(self):
		self._return_in_parts("119.69", ["12"])
		note = frappe.db.get_value("Purchase Invoice", {"rt_external_id": ["like", "supplier_return:%"]})
		(cent,) = frappe.get_all(
			"GL Entry",
			filters={
				"voucher_no": note,
				"account": frappe.db.get_value("Company", self.company, "round_off_account"),
				"is_cancelled": 0,
			},
			fields=["debit", "credit", "cost_center"],
		)
		# The invoice credited Round Off with the cent; the return gives it back.
		self.assertEqual((Decimal(str(cent["debit"])), Decimal(str(cent["credit"]))), (Decimal("0.01"), 0))
		self.assertTrue(cent["cost_center"])

	def test_a_return_of_free_goods_posts_and_owes_nothing(self):
		self._billed(free=True)
		self.assertEqual(self._return(), (Decimal(0), Decimal(0)))

	def test_a_billed_return_posts_a_receipt_return_and_a_debit_note(self):
		store = self._billed()
		outcome, ack = self._post(store, self._return_item())
		self.assertEqual(outcome, "posted", ack)
		receipt_return = frappe.get_doc("Purchase Receipt", ack["documentRef"]["name"])
		self.assertEqual((receipt_return.is_return, receipt_return.docstatus), (1, 1))
		(sle,) = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": receipt_return.name, "is_cancelled": 0},
			fields=["actual_qty"],
		)
		self.assertEqual(Decimal(str(sle["actual_qty"])), Decimal("-2"))
		(debit_note,) = frappe.get_all(
			"Purchase Invoice",
			filters={"rt_external_id": f"supplier_return:{RETURN_REF}", "docstatus": 1},
			fields=["name", "is_return", "grand_total"],
		)
		print(f"RT-1692 bench debit note: {debit_note}")
		self.assertEqual(debit_note["is_return"], 1)
		self.assertEqual(Decimal(str(debit_note["grand_total"])), Decimal("-19.95"))  # 2 x 8.75 + 14% VAT

	def _reading(self, max_rows=10000):
		"""One supplier balance report of the site, limited to this test's supplier and documents."""
		from retail_tower_erpnext_connector.connector.supplier_balance import contracts, frappe_glue, reader

		request = contracts.SupplierBalanceRequest.from_wire(
			{
				"requestRef": "0d169200-0000-7000-8000-0000000000ff",
				"requestedAt": "2026-12-03T12:00:00Z",
				"expiresAt": "2099-01-01T00:00:00Z",
				"currencyCode": frappe.db.get_value("Company", self.company, "default_currency"),
				"maxRows": max_rows,
			}
		)
		source = frappe_glue.FrappeBalanceSource()
		source.open_snapshot()
		wire = reader.build_report(source, request, read_at="2026-12-03T12:00:01.000Z").to_wire()
		if wire["outcome"] == "failed":
			return wire["failureCode"]
		mine = "rt1692-bench-test"
		return (
			{
				d["externalId"]: d["outstandingAmount"]
				for d in wire["openDocuments"]
				if d["sourceSystem"] == mine
			},
			[d["externalId"] for d in wire["cancelledDocuments"] if d["sourceSystem"] == mine],
			[s["ledgerBalance"] for s in wire["suppliers"] if s["supplierRef"] == SUPPLIER_REF],
		)

	def test_the_reading_follows_the_invoice_the_credit_and_the_payment_that_uses_it(self):
		invoice, note = f"supplier_invoice:{INVOICE_REF}", f"supplier_return:{RETURN_REF}"
		store = self._billed()
		self.assertEqual(self._reading(), ({invoice: "119.7"}, [], ["119.7"]))
		self.assertEqual(self._reading(max_rows=1), "result_too_large")
		self.assertEqual(self._post(store, self._payment_item("110.00"))[0], "posted")
		self._return()
		self.assertEqual(self._reading(), ({invoice: "9.7", note: "-19.95"}, [], ["-10.25"]))

		# A second bill of the same supplier, by hand and with no Retail Tower key: only in the supplier's total.
		first = frappe.get_doc("Purchase Invoice", {"rt_external_id": invoice, "docstatus": 1})
		other = frappe.copy_doc(first)
		other.update({"rt_external_id": None, "rt_source_system": None, "bill_no": "BY-HAND"})
		for row in other.items:
			row.update({"purchase_receipt": None, "pr_detail": None})
		other.insert(ignore_permissions=True)
		other.reload()
		other.submit()
		self.assertEqual(self._reading(), ({invoice: "9.7", note: "-19.95"}, [], ["109.45"]))
		other.reload()
		other.cancel()
		self.assertEqual(self._reading(), ({invoice: "9.7", note: "-19.95"}, [], ["-10.25"]))

	def _credit_payment(self, money, invoice_part, credit, payment_ref):
		item = self._payment_item(money)
		from retail_tower_erpnext_connector.connector.posting import contracts as c

		body = item.supplier_payment
		(allocation,) = body.allocations
		return replace(
			item,
			external_id=f"supplier_payment:{payment_ref}",
			supplier_payment=replace(
				body,
				payment_ref=payment_ref,
				allocations=(replace(allocation, amount=invoice_part),),
				credits=(c.SupplierPaymentCredit(f"supplier_return:{RETURN_REF}", credit),),
			),
		)

	def test_a_payment_uses_supplier_credit_and_never_more_than_is_left(self):
		store = self._billed()
		self.assertEqual(self._post(store, self._payment_item("110.00"))[0], "posted")
		self._return()  # 9.70 still owed, less than the 19.95 returned: all of it stays credit
		refs = [f"0d169200-0000-7000-8000-0000000000e{n}" for n in range(3)]
		outcome, ack = self._post(store, self._credit_payment("1.00", "9.70", "8.70", refs[0]))
		self.assertEqual(outcome, "posted", ack)
		payment = frappe.get_doc("Payment Entry", ack["documentRef"]["name"])
		self.assertEqual(
			(Decimal(str(payment.paid_amount)), Decimal(str(payment.unallocated_amount))), (Decimal("1"), 0)
		)
		note = f"supplier_return:{RETURN_REF}"
		self.assertEqual(self._reading(), ({note: "-11.25"}, [], ["-11.25"]))

		# The same work item again changes nothing.
		again, replay = self._post(_Store(), self._credit_payment("1.00", "9.70", "8.70", refs[0]))
		self.assertEqual((again, replay["documentRef"]), ("posted", ack["documentRef"]))
		self.assertEqual(self._reading()[0], {note: "-11.25"})

	def test_a_payment_whose_debit_note_was_cancelled_since_is_reconciled_never_refused(self):
		store = self._billed()
		self.assertEqual(self._post(store, self._payment_item("110.00"))[0], "posted")
		self._return()
		item = self._credit_payment("1.00", "9.70", "8.70", "0d169200-0000-7000-8000-0000000000e5")
		_, first = self._post(store, item)
		frappe.get_doc("Purchase Invoice", {"rt_external_id": f"supplier_return:{RETURN_REF}"}).cancel()
		outcome, ack = self._post(_Store(), item)  # offered again: the first acknowledgement was lost
		self.assertEqual(
			(outcome, ack["documentRef"]), ("reconciliation_required", first["documentRef"]), ack
		)

	def test_more_credit_than_is_left_refuses_the_payment_and_writes_nothing(self):
		store = self._billed()
		self.assertEqual(self._post(store, self._payment_item("50.00"))[0], "posted")
		self._return("7")  # 69.83 returned, 69.70 owed: credit
		before = self._reading()
		item = self._credit_payment("0.10", "69.70", "69.60", "0d169200-0000-7000-8000-0000000000e4")
		over = replace(
			item,
			supplier_payment=replace(
				item.supplier_payment,
				credits=tuple(replace(x, amount="69.84") for x in item.supplier_payment.credits),
			),
		)
		outcome, ack = self._post(store, over)
		self.assertEqual(outcome, "permanently_rejected", ack)
		self.assertIn("credit_not_available", ack["reason"]["message"])
		self.assertEqual(self._reading(), before)
		self.assertEqual(self._post(store, item)[0], "posted")
		self.assertEqual(self._reading()[2], ["-0.23"])

	def test_a_document_cancelled_in_erpnext_is_reported_as_cancelled(self):
		self._billed()
		invoice = f"supplier_invoice:{INVOICE_REF}"
		frappe.get_doc("Purchase Invoice", {"rt_external_id": invoice, "docstatus": 1}).cancel()
		self.assertEqual(self._reading(), ({}, [invoice], []))
