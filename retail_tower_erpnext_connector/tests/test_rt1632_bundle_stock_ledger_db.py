# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1632 bench evidence: the Stock Ledger post-write check for a Product Bundle on a REAL ERPNext v16 site.

RT-1285 skipped an invoice with Packed Item rows because it was not proven which row ERPNext v16 names in a
bundle's Stock Ledger Entries. This module posts Retail Tower work items through ``frappe_glue.post_work_item`` on
the bench site, so the check runs inside the real submit savepoint against the entries ERPNext itself wrote:

* a sale with a Product Bundle row (2 x TEA + 1 x SUGAR per bundle), a plain stock row and a non-stock row;
* a return of one bundle of that sale (a credit note that moves the components back in);
* a void of a second sale holding only a bundle (a credit note for the whole sale).

Each must ack ``posted`` (the glue's own check passed), and the test then reads the live Packed Items and Stock
Ledger Entries independently and prints them for the evidence log: each packed stock component has exactly one
entry, whose ``voucher_detail_no`` is the bundle's Sales Invoice Item row (``selling_controller.get_item_list``),
on its Warehouse, for exactly its signed quantity; the plain stock row has exactly one; the non-stock row and
nothing else has none.

Isolation as in ``test_rt1285_stock_ledger_db``: everything runs in the test transaction with ``frappe.db.commit``
patched to a no-op and is rolled back in cleanup. Runs only on a bench (``bench --site <site> run-tests``); without
a connected site it skips.
"""

import unittest
from collections import Counter
from decimal import Decimal
from unittest import mock

try:
	import frappe
except ImportError:  # the frappe-free unit-test environment
	frappe = None

STORE = "7b1e2a3b-4c5d-4e6f-8a9b-0c1d2e3f1632"
CUSTOMER = "RT1632 Bench Customer"
TEA, SUGAR, SERVICE, KIT = "RT1632-TEA", "RT1632-SUGAR", "RT1632-SERVICE", "RT1632-KIT"
STOCK_ITEMS = (TEA, SUGAR)
BUNDLE = ((TEA, 2), (SUGAR, 1))  # per one KIT
LINE = {
	KIT: "0d163200-0000-7000-8000-000000000001",
	TEA: "0d163200-0000-7000-8000-000000000002",
	SERVICE: "0d163200-0000-7000-8000-000000000003",
}
VOID_LINE = "0d163200-0000-7000-8000-000000000004"


def _connected_site() -> bool:
	return frappe is not None and bool(getattr(getattr(frappe, "local", None), "site", None))


class _Client:
	"""Records the acks the glue sends (no Backend-Core on the bench)."""

	def __init__(self):
		self.acks = []

	def ack_outcome(self, ref, request, idempotency_key):
		self.acks.append(request.to_wire())


class TestProductBundleStockLedgerOnBench(unittest.TestCase):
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

		self.addCleanup(frappe.clear_cache)  # after the rollback: ERPNext caches the fiscal years
		self.addCleanup(frappe.db.rollback)
		patcher = mock.patch.object(frappe.db, "commit", lambda *args, **kwargs: None)
		patcher.start()
		self.addCleanup(patcher.stop)
		ensure_fiscal_year(2026)  # the fixed dates below
		self.warehouse = self._prepare_site()

	# ------------------------------------------------------------------ site fixtures (rolled back)

	def _prepare_site(self) -> str:
		company = self.company
		warehouse = frappe.get_all(
			"Warehouse",
			filters={"company": company, "is_group": 0},
			pluck="name",
			order_by="name asc",
			limit=1,
		)[0]
		group = frappe.db.get_value("Item Group", {"is_group": 0}, "name", order_by="name asc")
		for code in (*STOCK_ITEMS, SERVICE, KIT):
			if not frappe.db.exists("Item", code):
				frappe.get_doc(
					{
						"doctype": "Item",
						"item_code": code,
						"item_name": code,
						"item_group": group,
						"stock_uom": "Nos",
						"is_stock_item": int(code in STOCK_ITEMS),
						"is_sales_item": 1,
						"valuation_rate": 20,
					}
				).insert(ignore_permissions=True, set_name=code)
		if not frappe.db.exists("Product Bundle", KIT):
			frappe.get_doc(
				{
					"doctype": "Product Bundle",
					"new_item_code": KIT,
					"items": [{"item_code": code, "qty": qty, "uom": "Nos"} for code, qty in BUNDLE],
				}
			).insert(ignore_permissions=True)
		if not frappe.db.exists("Customer", CUSTOMER):
			frappe.get_doc(
				{
					"doctype": "Customer",
					"customer_name": CUSTOMER,
					"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}),
					"territory": frappe.db.get_value("Territory", {"is_group": 0}),
				}
			).insert(ignore_permissions=True)
		mop = frappe.get_doc("Mode of Payment", "Cash")
		if not any(row.company == company for row in mop.accounts):
			cash = frappe.db.get_value("Company", company, "default_cash_account") or frappe.db.get_value(
				"Account", {"company": company, "account_type": "Cash", "is_group": 0}
			)
			mop.append("accounts", {"company": company, "default_account": cash})
			mop.save(ignore_permissions=True)
		receipt = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"stock_entry_type": "Material Receipt",
				"company": company,
				# Before the sales' business date: the glue posts on that date.
				"set_posting_time": 1,
				"posting_date": "2026-01-02",
				"posting_time": "08:00:00",
				"items": [
					{
						"item_code": code,
						"qty": 20,
						"t_warehouse": warehouse,
						"basic_rate": 20,
						"uom": "Nos",
						"conversion_factor": 1,
					}
					for code in STOCK_ITEMS
				],
			}
		)
		receipt.insert(ignore_permissions=True)
		receipt.submit()
		return warehouse

	# ------------------------------------------------------------------ work items

	@staticmethod
	def _line(ref, code, unit, qty, amount):
		return {
			"lineRef": ref,
			"lineName": code,
			"unitPrice": unit,
			"currencyCode": "EGP",
			"quantity": qty,
			"lineAmount": amount,
			"taxAmount": None,
			"unit": "each",
			"erpnextItemRef": {"doctype": "Item", "name": code},
		}

	def _sale(self, external_id, sale_ref, lines, total):
		return {
			"saleRef": sale_ref,
			"storeId": STORE,
			"currencyCode": "EGP",
			"posTotal": total,
			"occurredAt": "2026-06-01T10:00:00Z",
			"businessDate": "2026-06-01",
			"sourceSystem": "pos-pulse",
			"externalId": external_id,
			"lines": lines,
			"tenders": [{"method": "cash", "amount": total}],
		}

	def _work_item(self, ref, kind, sale, **extra):
		from retail_tower_erpnext_connector.connector.posting import contracts as c

		return c.PostingWorkItem.from_wire(
			{
				"workItemRef": ref,
				"kind": kind,
				"sourceSystem": "pos-pulse",
				"externalId": sale["externalId"],
				"payloadHash": "d" * 64,
				"businessDate": "2026-06-01",
				"itemCursor": f"c-{ref[-4:]}",
				"sale": sale,
				**extra,
			}
		)

	def _first_sale(self):
		lines = [
			self._line(LINE[KIT], KIT, "150.00", "2", "300.00"),
			self._line(LINE[TEA], TEA, "100.00", "1", "100.00"),
			self._line(LINE[SERVICE], SERVICE, "20.00", "1", "20.00"),
		]
		return self._sale("POS-RT1632-BENCH-1", "22222222-2222-4222-8222-222222221632", lines, "420.00")

	def _second_sale(self):
		lines = [self._line(VOID_LINE, KIT, "150.00", "1", "150.00")]
		return self._sale("POS-RT1632-BENCH-2", "22222222-2222-4222-8222-222222221633", lines, "150.00")

	def _post(self, work_item):
		from retail_tower_erpnext_connector.connector.posting import frappe_glue
		from retail_tower_erpnext_connector.connector.posting.frappe_store import FrappePostingLogStore
		from retail_tower_erpnext_connector.connector.posting.tender import TenderModeMap
		from retail_tower_erpnext_connector.connector.posting.uom import (
			PreResolvedWarehouse,
			StoreCustomerMap,
			UomMap,
		)

		client = _Client()
		outcome = frappe_glue.post_work_item(
			work_item,
			client=client,
			store=FrappePostingLogStore(),
			uom_map=UomMap({"each": "Nos"}),
			warehouses=PreResolvedWarehouse({STORE: {"doctype": "Warehouse", "name": self.warehouse}}),
			customers=StoreCustomerMap({STORE: CUSTOMER}),
			tenders=TenderModeMap({"cash": "Cash"}),
			correlation_id="rt1632-bench",
		)
		self.assertEqual(outcome, "posted", client.acks)
		return frappe.get_doc("Sales Invoice", client.acks[-1]["documentRef"]["name"])

	# ------------------------------------------------------------------ the independent ledger read

	def _assert_ledger(self, label, doc, *, inward):
		"""Read the live Packed Items and SLEs of ``doc`` and hold them to the RT-1632 rule, independently of the glue."""
		self.assertEqual((doc.docstatus, doc.update_stock, doc.is_return), (1, 1, int(inward)))
		ledger = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_type": "Sales Invoice", "voucher_no": doc.name, "is_cancelled": 0},
			fields=["voucher_detail_no", "item_code", "actual_qty", "warehouse"],
		)
		print(f"RT-1632 bench {label} {doc.name}:")
		for row in doc.items:
			print(
				f"  row {row.idx} {row.name} {row.item_code} stock_qty={row.stock_qty} warehouse={row.warehouse}"
			)
		for packed in doc.packed_items:
			print(
				f"  packed {packed.idx} {packed.name} parent_detail_docname={packed.parent_detail_docname}"
				f" {packed.item_code} qty={packed.qty} warehouse={packed.warehouse}"
			)
		for sle in ledger:
			print(
				f"  SLE {sle.voucher_detail_no} {sle.item_code} actual_qty={sle.actual_qty} {sle.warehouse}"
			)

		def signed(qty):
			qty = abs(Decimal(str(qty)))
			return qty if inward else -qty

		expected_total = 0
		for row in doc.items:
			sles = Counter(
				(sle.item_code, sle.warehouse, Decimal(str(sle.actual_qty)))
				for sle in ledger
				if sle.voucher_detail_no == row.name
			)
			if row.item_code == KIT:
				components = [p for p in doc.packed_items if p.parent_detail_docname == row.name]
				self.assertEqual(len(components), len(BUNDLE), f"{label}: row {row.idx} packed items")
				expected = Counter((p.item_code, self.warehouse, signed(p.qty)) for p in components)
				per_kit = {code: Decimal(qty) for code, qty in BUNDLE}
				for p in components:  # the packed qty is the component per bundle x the row's stock qty
					self.assertEqual(
						abs(Decimal(str(p.qty))), per_kit[p.item_code] * abs(Decimal(str(row.stock_qty)))
					)
			elif row.item_code in STOCK_ITEMS:
				expected = Counter({(row.item_code, self.warehouse, signed(row.stock_qty)): 1})
			else:
				expected = Counter()
			self.assertEqual(sles, expected, f"{label}: row {row.idx} {row.item_code}")
			expected_total += sum(expected.values())
		self.assertEqual(len(ledger), expected_total, f"{label}: a stray Stock Ledger Entry")
		return ledger

	# ------------------------------------------------------------------ the proof

	def test_a_bundle_sale_return_and_void_pass_the_stock_ledger_check(self):
		first = self._first_sale()
		sale = self._post(self._work_item("16320000-0000-4000-8000-000000000001", "sale_post", first))
		self.assertEqual(len(self._assert_ledger("sale", sale, inward=False)), 3)

		returned = {
			"sourceSystem": "pos-pulse",
			"externalId": first["externalId"],
			"reversalKind": "return",
			"recordedAt": "2026-06-05T09:10:00Z",
			"businessDate": "2026-06-05",
			"returnLines": [
				{"lineRef": LINE[KIT], "quantity": "1", "lineAmount": "150.00", "taxAmount": None}
			],
			"refundTenders": [{"method": "cash", "amount": "150.00"}],
		}
		credit = self._post(
			self._work_item("16320000-0000-4000-8000-000000000002", "reversal", first, reversalOf=returned)
		)
		self.assertEqual(len(self._assert_ledger("return", credit, inward=True)), 2)

		second = self._second_sale()
		voided_sale = self._post(self._work_item("16320000-0000-4000-8000-000000000003", "sale_post", second))
		self.assertEqual(len(self._assert_ledger("sale-to-void", voided_sale, inward=False)), 2)
		void = {
			"sourceSystem": "pos-pulse",
			"externalId": second["externalId"],
			"reversalKind": "void",
			"recordedAt": "2026-06-02T10:00:00Z",
			"businessDate": "2026-06-02",
		}
		void_note = self._post(
			self._work_item("16320000-0000-4000-8000-000000000004", "reversal", second, reversalOf=void)
		)
		self.assertEqual(len(self._assert_ledger("void", void_note, inward=True)), 2)
