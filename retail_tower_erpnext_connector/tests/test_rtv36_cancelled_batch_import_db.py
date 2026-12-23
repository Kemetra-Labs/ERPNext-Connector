# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-36 bench evidence: a cancelled batch document read by the stock import on a REAL ERPNext v16 site.

On cancellation ERPNext clears ``serial_and_batch_bundle`` on the voucher's ledger rows and keeps the cancelled
Serial and Batch Bundle. Each test submits a real ERPNext document, reads it with the real
:class:`FrappeLedgerSource`, cancels it and reads it again:

* every row read before the cancellation is read again at the same position with the same values;
* every row of a batch document names its Batch, and the rows add up to 0 per Batch;
* a cancelled serial reconciliation is read from its own ledger quantity, never as an untracked Item.

Isolation as in ``test_rt1632_bundle_stock_ledger_db``: the test transaction with ``frappe.db.commit`` patched to
a no-op, rolled back in cleanup. Runs only on a bench (``bench --site <site> run-tests``); without a connected
site it skips.
"""

import unittest
import uuid
from collections import defaultdict
from decimal import Decimal
from unittest import mock

try:
	import frappe
except ImportError:  # the frappe-free unit-test environment
	frappe = None

SUPPLIER = "RTV36 Bench Supplier"


def _connected_site() -> bool:
	return frappe is not None and bool(getattr(getattr(frappe, "local", None), "site", None))


class TestCancelledBatchImportOnBench(unittest.TestCase):
	def setUp(self):
		if not _connected_site():
			self.skipTest("needs a bench site with the app installed (bench run-tests)")
		from retail_tower_erpnext_connector.provisioner import site_ops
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
		frappe.db.set_single_value("Stock Settings", "enable_serial_and_batch_no_for_item", 1)

		self.tag = uuid.uuid4().hex[:8]
		self.group = frappe.db.get_value("Item Group", {"is_group": 0}, "name", order_by="name asc")
		self.temporary = frappe.db.get_value(
			"Account", {"company": self.company, "account_type": "Temporary", "is_group": 0}
		)
		if not frappe.db.exists("Supplier", {"supplier_name": SUPPLIER}):
			group = frappe.db.get_value("Supplier Group", {"is_group": 0})
			self._insert({"doctype": "Supplier", "supplier_name": SUPPLIER, "supplier_group": group})
		self.supplier = frappe.db.get_value("Supplier", {"supplier_name": SUPPLIER})
		self.warehouse = self._warehouse("A")
		self.item = self._item("MED", has_batch_no=1)
		self.b1, self.b2 = (
			self._insert({"doctype": "Batch", "batch_id": f"{b}-{self.tag}", "item": self.item}).name
			for b in ("B1", "B2")
		)

	# ------------------------------------------------------------------ fixtures (rolled back)

	@staticmethod
	def _insert(values):
		return frappe.get_doc(values).insert(ignore_permissions=True)

	def _warehouse(self, name):
		return self._insert(
			{"doctype": "Warehouse", "warehouse_name": f"RTV36-{name}-{self.tag}", "company": self.company}
		).name

	def _item(self, code, **fields):
		code = f"RTV36-{code}-{self.tag}"
		return (
			frappe.get_doc(
				{
					"doctype": "Item",
					"item_code": code,
					"item_name": code,
					"item_group": self.group,
					"stock_uom": "Nos",
					"is_stock_item": 1,
					"is_purchase_item": 1,
					"valuation_rate": 10,
					**fields,
				}
			)
			.insert(ignore_permissions=True, set_name=code)
			.name
		)

	def _bundle(self, voucher_type, entries):
		return self._insert(
			{
				"doctype": "Serial and Batch Bundle",
				"item_code": self.item,
				"warehouse": self.warehouse,
				"company": self.company,
				"type_of_transaction": "Inward",
				"voucher_type": voucher_type,
				"posting_datetime": frappe.utils.now_datetime(),
				"entries": [
					{"batch_no": b, "qty": q, "warehouse": self.warehouse, "incoming_rate": 10}
					for b, q in entries
				],
			}
		).name

	def _submit(self, values):
		doc = self._insert({"company": self.company, **values})
		doc.submit()
		return doc

	def _receipt(self, *entries, **row):
		"""A Purchase Receipt row: one batch by its fields, several through one bundle."""
		if len(entries) == 1:
			tracking = {"batch_no": entries[0][0], "use_serial_batch_fields": 1}
		else:
			tracking = {
				"serial_and_batch_bundle": self._bundle("Purchase Receipt", entries),
				"use_serial_batch_fields": 0,
			}
		return self._submit(
			{
				"doctype": "Purchase Receipt",
				"supplier": self.supplier,
				"items": [
					{
						"item_code": self.item,
						"qty": sum(q for _, q in entries),
						"rate": 10,
						"warehouse": self.warehouse,
						**tracking,
						**row,
					}
				],
			}
		)

	def _reconcile(self, qty, purpose="Stock Reconciliation", **row):
		row = row or {"batch_no": self.b1, "use_serial_batch_fields": 1}
		values = {
			"doctype": "Stock Reconciliation",
			"purpose": purpose,
			"items": [
				{
					"item_code": self.item,
					"warehouse": self.warehouse,
					"qty": qty,
					"valuation_rate": 10,
					**row,
				}
			],
		}
		if purpose == "Opening Stock":
			values["expense_account"] = self.temporary
		return self._submit(values)

	# ------------------------------------------------------------------ the read

	def _read(self, doc, warehouse=None):
		from retail_tower_erpnext_connector.connector.stock_import.contracts import StockImportRequest
		from retail_tower_erpnext_connector.connector.stock_import.frappe_glue import FrappeLedgerSource
		from retail_tower_erpnext_connector.connector.stock_import.reader import read_report

		request = StockImportRequest(
			request_ref="11111111-1111-4111-8111-111111111111",
			run_ref="22222222-2222-4222-8222-222222222222",
			page_seq=0,
			store_id="33333333-3333-4333-8333-333333333333",
			erpnext_warehouse_ref=warehouse or self.warehouse,
			after=None,
			settle_seconds=0,
			overlap_seconds=0,
			max_rows=200,
			item_cursor="c-1",
		)
		report = read_report(FrappeLedgerSource(), request, read_at="2026-12-23T10:00:00.000Z")
		self.assertTrue(report.exhausted)
		rows = [row.to_wire() for row in report.rows if row.voucher_no == doc.name]
		for row in rows:
			batch = (row["erpnextBatchRef"] or {}).get("name")
			print(
				f"RTV-36 {self._testMethodName}: {row['ledgerEntryRef']}[{row['entryIndex']}]"
				f" {row['actualQty']} batch={batch} cancelled={row['isCancelled']}"
			)
		return rows

	def _cancel_and_compare(self, doc, before, warehouse=None):
		"""Cancel, read again, and check that the rows read before are unchanged apart from the flag."""
		frappe.get_doc(doc.doctype, doc.name).cancel()
		after = self._read(doc, warehouse)
		by_position = {(r["ledgerEntryRef"], r["entryIndex"]): r for r in after}
		self.assertEqual(len(by_position), len(after))
		self.assertEqual(len(after), 2 * len(before))
		for row in before:
			again = by_position[(row["ledgerEntryRef"], row["entryIndex"])]
			self.assertEqual({**row, "isCancelled": True}, again)
		return after

	def _check(self, doc, expected, warehouse=None):
		"""``expected``: the signed (batch, quantity) rows of the submitted document, in read order."""
		before = self._read(doc, warehouse)
		self.assertEqual(
			[(r["erpnextBatchRef"]["name"], Decimal(r["actualQty"])) for r in before],
			[(b, Decimal(q)) for b, q in expected],
		)
		after = self._cancel_and_compare(doc, before, warehouse)
		totals = defaultdict(Decimal)
		for row in after:
			self.assertIsNotNone(row["erpnextBatchRef"], row)
			totals[row["erpnextBatchRef"]["name"]] += Decimal(row["actualQty"])
		self.assertEqual(set(totals.values()), {Decimal(0)}, totals)

	# ------------------------------------------------------------------ cases

	def test_receipt_of_one_batch(self):
		self._check(self._receipt((self.b1, 4)), [(self.b1, 4)])

	def test_receipt_of_several_batches(self):
		self._check(self._receipt((self.b1, 3), (self.b2, 2)), [(self.b1, 3), (self.b2, 2)])

	def test_receipt_with_a_rejected_warehouse(self):
		rejected = self._warehouse("REJ")
		doc = self._receipt((self.b1, 3), received_qty=5, rejected_qty=2, rejected_warehouse=rejected)
		# ``_check`` cancels, so read the rejected side first and compare it after the cancellation.
		before = self._read(doc, rejected)
		self._check(doc, [(self.b1, 3)])
		after = self._read(doc, rejected)
		self.assertEqual([Decimal(r["actualQty"]) for r in before], [Decimal(2)])
		self.assertEqual([Decimal(r["actualQty"]) for r in after], [Decimal(2), Decimal(-2)])
		self.assertEqual({r["erpnextBatchRef"]["name"] for r in after}, {self.b1})

	def _landed_cost(self, receipt):
		"""Submit a Landed Cost Voucher: ERPNext reverses and re-posts the receipt with the same bundle."""
		doc = frappe.get_doc(
			{
				"doctype": "Landed Cost Voucher",
				"company": self.company,
				"distribute_charges_based_on": "Qty",
				"purchase_receipts": [
					{
						"receipt_document_type": "Purchase Receipt",
						"receipt_document": receipt.name,
						"supplier": self.supplier,
						"grand_total": receipt.base_grand_total,
					}
				],
				"taxes": [
					{
						"description": "Freight",
						"amount": 5,
						"expense_account": frappe.db.get_value(
							"Company", self.company, "default_expense_account"
						),
					}
				],
			}
		)
		doc.get_items_from_purchase_receipts()
		doc.insert(ignore_permissions=True)
		doc.submit()
		return doc

	def test_receipt_with_a_landed_cost_voucher(self):
		for entries in (((self.b1, 4),), ((self.b1, 3), (self.b2, 2))):
			with self.subTest(batches=len(entries)):
				doc = self._receipt(*entries)
				landed_cost = self._landed_cost(doc)
				self.assertEqual(len(self._read(doc)), 3 * len(entries))
				landed_cost.cancel()  # ERPNext refuses to cancel the receipt first; re-posts it again
				before = self._read(doc)
				self.assertEqual(len(before), 5 * len(entries))
				frappe.get_doc(doc.doctype, doc.name).cancel()
				after = self._read(doc)
				self.assertEqual(len(after), 6 * len(entries))
				self.assertEqual([{**r, "isCancelled": True} for r in before], after[: len(before)])
				totals = defaultdict(Decimal)
				for row in after:
					totals[row["erpnextBatchRef"]["name"]] += Decimal(row["actualQty"])
				self.assertEqual(dict(totals), {b: Decimal(0) for b, _ in entries})

	def test_material_transfer(self):
		self._receipt((self.b1, 5))
		target = self._warehouse("B")
		doc = self._submit(
			{
				"doctype": "Stock Entry",
				"stock_entry_type": "Material Transfer",
				"items": [
					{
						"item_code": self.item,
						"qty": 2,
						"s_warehouse": self.warehouse,
						"t_warehouse": target,
						"batch_no": self.b1,
						"use_serial_batch_fields": 1,
					}
				],
			}
		)
		before = self._read(doc, target)
		self._check(doc, [(self.b1, -2)])
		self.assertEqual([Decimal(r["actualQty"]) for r in before], [Decimal(2)])
		after = self._read(doc, target)
		self.assertEqual(
			[(r["erpnextBatchRef"]["name"], Decimal(r["actualQty"])) for r in after],
			[(self.b1, Decimal(2)), (self.b1, Decimal(-2))],
		)

	def test_opening_stock(self):
		self._check(self._reconcile(5, "Opening Stock"), [(self.b1, 5)])

	def test_opening_stock_of_several_batches(self):
		bundle = self._bundle("Stock Reconciliation", [(self.b1, 4), (self.b2, 6)])
		doc = self._reconcile(10, "Opening Stock", serial_and_batch_bundle=bundle)
		self._check(doc, [(self.b1, 4), (self.b2, 6)])

	def test_count_up(self):
		self._receipt((self.b1, 10))
		self._check(self._reconcile(12), [(self.b1, -10), (self.b1, 12)])

	def test_count_down(self):
		self._receipt((self.b1, 4))
		self._check(self._reconcile(3), [(self.b1, -4), (self.b1, 3)])

	def test_count_to_zero(self):
		self._receipt((self.b1, 10))
		self._check(self._reconcile(0), [(self.b1, -10)])

	def test_count_with_equal_totals_and_another_batch_mix(self):
		"""Both bundles hold 18, so only the read order tells an original from a reverse."""
		self._receipt((self.b1, 10))
		self._receipt((self.b2, 8))
		bundle = self._bundle("Stock Reconciliation", [(self.b1, 12), (self.b2, 6)])
		doc = self._reconcile(18, reconcile_all_serial_batch=1, serial_and_batch_bundle=bundle)
		self._check(doc, [(self.b1, -10), (self.b2, -8), (self.b1, 12), (self.b2, 6)])

	def test_serial_reconciliation_reports_its_own_ledger_quantity(self):
		self.item = self._item("SER", has_serial_no=1)
		serials = "\n".join(f"{s}-{self.tag}" for s in ("S1", "S2", "S3"))
		opening = self._reconcile(3, "Opening Stock", serial_no=serials, use_serial_batch_fields=1)
		self.assertEqual([Decimal(r["actualQty"]) for r in self._read(opening)], [Decimal(3)])
		count = self._reconcile(2, serial_no="\n".join(serials.split("\n")[:2]), use_serial_batch_fields=1)
		before = self._read(count)
		self.assertEqual([Decimal(r["actualQty"]) for r in before], [Decimal(-3), Decimal(2)])
		after = self._cancel_and_compare(count, before)
		self.assertEqual(sum(Decimal(r["actualQty"]) for r in after), 0)
		self.assertEqual({r["erpnextBatchRef"] for r in after}, {None})
