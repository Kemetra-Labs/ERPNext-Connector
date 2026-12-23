# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-31 slice 4a: what happens to opening stock once the shop trades, on a REAL ERPNext v16 site.

``test_opening_db`` proves that the opening documents post and end at zero. This module goes one step further, with
the Connector's own work items (``frappe_glue.post_work_item``, as the poller sends them) on top of an opening:

* opening stock, then a sale: cost of goods sold is the opening price, not the Item's own valuation rate and not
  the price of a later receipt; Temporary Opening is untouched; a replay creates nothing;
* opening stock, then a count increase: the extra units enter at the opening price against the Company's stock
  adjustment account, never against Temporary Opening, and the next sale is still costed at the opening price;
* the same after the opening stock was sold out;
* an Item opened at a confirmed zero cost sells at zero cost, and its count posts at zero cost in one document with
  ordinary Items; a line whose cost ERPNext does not know is refused alone (RTV-49).

Isolation as in ``test_vat_posting_db``: the test transaction with ``frappe.db.commit`` patched to a no-op, rolled
back in cleanup. Runs only on a bench (``bench --site <site> run-tests``); without a connected site it skips.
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

STORE = "0d310400-0000-7000-8000-0000000000aa"
BATCH = "0d310400-0000-7000-8000-000000000001"
PART = "0d310400-0000-7000-8000-000000000002"
CUSTOMER = "RTV31 Bench Customer"
ITEM = "RTV31-OPEN"
FREE = "RTV31-FREE"
CUTOVER = "2026-06-01"


def _connected_site() -> bool:
	return frappe is not None and bool(getattr(getattr(frappe, "local", None), "site", None))


def _d(value) -> Decimal:
	return Decimal(str(value or 0))


class _Client:
	def __init__(self):
		self.acks = []

	def ack_outcome(self, ref, request, idempotency_key=None):
		self.acks.append(request.to_wire())


class TestTradingOnOpeningStockOnBench(unittest.TestCase):
	def setUp(self):
		if not _connected_site():
			self.skipTest("needs a bench site with the app installed (bench run-tests)")
		from retail_tower_erpnext_connector.provisioner import site_ops
		from retail_tower_erpnext_connector.tests.bench_support import ensure_fiscal_year
		from retail_tower_erpnext_connector.tests.test_provisioner_site_ops_db import WIZARD_ARGS
		from retail_tower_erpnext_connector.tests.test_vat_posting_db import _posting_company

		if not site_ops.inspect()["setup_complete"]:
			site_ops.setup_wizard(WIZARD_ARGS)  # not undoable: only on a site that is not set up yet
		self.company = _posting_company()
		self.addCleanup(frappe.clear_cache)
		self.addCleanup(frappe.db.rollback)
		patcher = mock.patch.object(frappe.db, "commit", lambda *args, **kwargs: None)
		patcher.start()
		self.addCleanup(patcher.stop)
		ensure_fiscal_year(int(CUTOVER[:4]))
		site_ops.ensure_opening_writer({"company": self.company})
		site_ops.ensure_vat({"company": self.company, "registered": False})
		frappe.clear_cache()
		self._prepare_site()

	# ------------------------------------------------------------------ site fixtures (rolled back)

	def _prepare_site(self):
		company = self.company
		self.currency = frappe.db.get_value("Company", company, "default_currency")
		self.warehouse = frappe.get_doc(
			{"doctype": "Warehouse", "warehouse_name": "RTV31 Bench Store", "company": company}
		).insert(ignore_permissions=True)
		self.warehouse = self.warehouse.name
		self.temporary = frappe.db.get_value(
			"Account", {"company": company, "account_type": "Temporary", "is_group": 0}
		)
		self.adjustment = frappe.db.get_value("Company", company, "stock_adjustment_account")
		self.cogs = frappe.db.get_value("Company", company, "default_expense_account")
		self.assertTrue(self.temporary and self.adjustment and self.cogs)
		self.assertEqual(len({self.temporary, self.adjustment, self.cogs}), 3)
		self.temporary_before = self._balance(self.temporary)
		group = frappe.db.get_value("Item Group", {"is_group": 0}, "name", order_by="name asc")
		for code in (ITEM, FREE):
			frappe.get_doc(
				{
					"doctype": "Item",
					"item_code": code,
					"item_name": code,
					"item_group": group,
					"stock_uom": "Nos",
					"is_stock_item": 1,
					"is_sales_item": 1,
					"valuation_method": "FIFO",
					"valuation_rate": 5,  # a decoy: cost of goods must come from the opening, not from here
				}
			).insert(ignore_permissions=True, set_name=code)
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

	# ------------------------------------------------------------------ work items

	def _post(self, kind, external_id, body, *, business_date=CUTOVER, source="pos-pulse"):
		from retail_tower_erpnext_connector.connector.posting import contracts as c
		from retail_tower_erpnext_connector.connector.posting import frappe_glue
		from retail_tower_erpnext_connector.connector.posting.frappe_store import FrappePostingLogStore
		from retail_tower_erpnext_connector.connector.posting.tender import TenderModeMap
		from retail_tower_erpnext_connector.connector.posting.uom import (
			PreResolvedWarehouse,
			StoreCustomerMap,
			UomMap,
		)

		item = c.PostingWorkItem.from_wire(
			{
				"workItemRef": str(uuid.uuid5(uuid.NAMESPACE_URL, external_id)),
				"kind": kind,
				"sourceSystem": source,
				"externalId": external_id,
				"payloadHash": "d" * 64,
				"businessDate": business_date,
				"itemCursor": "c-1",
				**body,
			}
		)
		client = _Client()
		outcome = frappe_glue.post_work_item(
			item,
			client=client,
			store=FrappePostingLogStore(),
			uom_map=UomMap({"each": "Nos"}),
			warehouses=PreResolvedWarehouse({STORE: {"doctype": "Warehouse", "name": self.warehouse}}),
			customers=StoreCustomerMap({STORE: CUSTOMER}),
			tenders=TenderModeMap({"cash": "Cash"}),
			correlation_id="rtv31-bench",
		)
		return outcome, client.acks[-1]

	def _posted(self, *args, **kwargs):
		outcome, ack = self._post(*args, **kwargs)
		self.assertEqual(outcome, "posted", ack)
		return ack["documentRef"]["name"]

	def _open(self, *lines):
		"""``lines`` are ``(item, quantity, rate)``. Posted twice: the replay must echo the same document."""
		body = {
			"openingStock": {
				"batchRef": BATCH,
				"partRef": PART,
				"partIndex": 1,
				"partCount": 1,
				"storeId": STORE,
				"warehouseRef": {"doctype": "Warehouse", "name": self.warehouse},
				"currencyCode": self.currency,
				"lines": [
					{
						"lineRef": f"L{i}",
						"erpnextItemRef": {"doctype": "Item", "name": code},
						"quantity": quantity,
						"unit": "each",
						"valuationRate": rate,
					}
					for i, (code, quantity, rate) in enumerate(lines, start=1)
				],
			}
		}
		name = self._posted("opening_stock", f"opening_stock:{PART}", body)
		self.assertEqual(self._posted("opening_stock", f"opening_stock:{PART}", body), name)
		return name

	def _sell(self, number, code, quantity, unit_price="20.00", business_date=CUTOVER):
		"""One cash sale, posted twice: the replay must echo the same Sales Invoice."""
		amount = str(Decimal(quantity) * Decimal(unit_price))
		body = {
			"sale": {
				"saleRef": f"0d310400-0000-7000-8000-0000000010{number:02d}",
				"storeId": STORE,
				"currencyCode": self.currency,
				"posTotal": amount,
				"occurredAt": f"{business_date}T10:00:00Z",
				"businessDate": business_date,
				"sourceSystem": "pos-pulse",
				"externalId": f"POS-RTV31-{number:04d}",
				"lines": [
					{
						"lineRef": f"0d310400-0000-7000-8000-0000000020{number:02d}",
						"lineName": code,
						"unitPrice": unit_price,
						"currencyCode": self.currency,
						"quantity": quantity,
						"lineAmount": amount,
						"taxAmount": None,
						"unit": "each",
						"erpnextItemRef": {"doctype": "Item", "name": code},
					}
				],
				"tenders": [{"method": "cash", "amount": amount}],
			}
		}
		key = f"POS-RTV31-{number:04d}"
		name = self._posted("sale_post", key, body, business_date=business_date)
		self.assertEqual(self._posted("sale_post", key, body, business_date=business_date), name)
		return name

	def _count(self, number, *lines, business_date="2026-06-10"):
		"""``lines`` are ``(item, counted quantity)``."""
		session = f"0d310400-0000-7000-8000-0000000030{number:02d}"
		body = {
			"count": {
				"countSessionRef": session,
				"chunk": 1,
				"chunkCount": 1,
				"storeId": STORE,
				"mappingBucketRef": "0d310400-0000-7000-8000-0000000000bb",
				"postingDatetime": f"{business_date}T12:00:00.000001Z",
				"lines": [
					{
						"lineSeq": i,
						"erpnextItemRef": {"doctype": "Item", "name": code},
						"warehouseRef": {"doctype": "Warehouse", "name": self.warehouse},
						"countedQuantity": quantity,
						"unit": "each",
					}
					for i, (code, quantity) in enumerate(lines, start=1)
				],
			}
		}
		return self._post("inventory_count", f"count:{session}", body, business_date=business_date)

	def _receive(self, quantity, rate, business_date, code=ITEM):
		doc = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"stock_entry_type": "Material Receipt",
				"company": self.company,
				"set_posting_time": 1,
				"posting_date": business_date,
				"posting_time": "08:00:00",
				"items": [
					{
						"item_code": code,
						"qty": quantity,
						"t_warehouse": self.warehouse,
						"basic_rate": rate,
						"allow_zero_valuation_rate": int(rate == 0),
					}
				],
			}
		)
		doc.insert(ignore_permissions=True)
		doc.submit()

	# ------------------------------------------------------------------ what ERPNext holds

	def _balance(self, account):
		rows = frappe.get_all(
			"GL Entry", filters={"account": account, "is_cancelled": 0}, fields=["debit", "credit"]
		)
		return sum((_d(r.debit) - _d(r.credit) for r in rows), Decimal(0))

	def _gl(self, voucher):
		"""Debit minus credit per account of one document, which must balance."""
		net = defaultdict(Decimal)
		for r in frappe.get_all(
			"GL Entry",
			filters={"voucher_no": voucher, "is_cancelled": 0},
			fields=["account", "debit", "credit"],
		):
			net[r.account] += _d(r.debit) - _d(r.credit)
		self.assertEqual(sum(net.values(), Decimal(0)), 0, net)
		return net

	def _bin(self, code):
		row = frappe.db.get_value(
			"Bin",
			{"item_code": code, "warehouse": self.warehouse},
			["actual_qty", "stock_value", "valuation_rate"],
			as_dict=True,
		)
		return _d(row.actual_qty), _d(row.stock_value), _d(row.valuation_rate)

	def _assert_only_the_opening_moved_temporary_opening(self, opening_value):
		self.assertEqual(self._balance(self.temporary) - self.temporary_before, -Decimal(opening_value))

	# ------------------------------------------------------------------ opening stock, then a sale

	def test_a_sale_after_the_opening_costs_the_opening_price(self):
		self._open((ITEM, "40", "12.5"))
		self._receive(10, 30, "2026-06-02")  # dearer stock behind the opening
		same_day = self._sell(1, ITEM, "3")
		later = self._sell(2, ITEM, "2", business_date="2026-06-03")
		self.assertEqual(self._gl(same_day)[self.cogs], Decimal("37.5"))
		self.assertEqual(self._gl(later)[self.cogs], Decimal("25"))
		self.assertEqual(self._bin(ITEM)[:2], (Decimal(45), Decimal("737.5")))  # 35 x 12.5 + 10 x 30
		self._assert_only_the_opening_moved_temporary_opening("500")

	def test_a_sale_larger_than_the_opening_takes_the_opening_first(self):
		self._open((ITEM, "4", "12.5"))
		self._receive(10, 30, "2026-06-02")
		sale = self._sell(1, ITEM, "6", business_date="2026-06-03")
		self.assertEqual(self._gl(sale)[self.cogs], Decimal("110"))  # 4 x 12.5 + 2 x 30
		self._assert_only_the_opening_moved_temporary_opening("50")

	def test_an_item_opened_at_a_confirmed_zero_cost_sells_at_zero_cost(self):
		self._open((FREE, "10", "0"), (ITEM, "40", "12.5"))
		sale = self._sell(1, FREE, "2")
		self.assertEqual(self._gl(sale)[self.cogs], 0)
		self.assertEqual(self._bin(FREE)[:2], (Decimal(8), Decimal(0)))
		self._assert_only_the_opening_moved_temporary_opening("500")

	# ------------------------------------------------------------------ opening stock, then a count

	def test_a_count_increase_after_the_opening_enters_at_the_opening_price(self):
		self._open((ITEM, "40", "12.5"))
		self._sell(1, ITEM, "3")
		outcome, ack = self._count(1, (ITEM, "42"))
		self.assertEqual(outcome, "posted", ack)
		name = ack["documentRef"]["name"]
		again, ack2 = self._count(1, (ITEM, "42"))
		self.assertEqual((again, ack2["documentRef"]["name"]), ("posted", name))
		self.assertEqual(self._gl(name)[self.adjustment], Decimal("-62.5"))  # 5 found x 12.5
		self.assertEqual(self._bin(ITEM), (Decimal(42), Decimal("525"), Decimal("12.5")))
		self._assert_only_the_opening_moved_temporary_opening("500")
		sale = self._sell(2, ITEM, "4", business_date="2026-06-12")
		self.assertEqual(self._gl(sale)[self.cogs], Decimal("50"))

	def test_a_count_increase_after_the_opening_was_sold_out_enters_at_the_opening_price(self):
		self._open((ITEM, "3", "12.5"))
		self._sell(1, ITEM, "3")
		outcome, ack = self._count(1, (ITEM, "2"))
		self.assertEqual(outcome, "posted", ack)
		self.assertEqual(self._gl(ack["documentRef"]["name"])[self.adjustment], Decimal("-25"))
		self.assertEqual(self._bin(ITEM), (Decimal(2), Decimal("25"), Decimal("12.5")))
		self._assert_only_the_opening_moved_temporary_opening("37.5")

	def test_a_count_of_an_item_opened_at_zero_cost_posts_and_does_not_stop_the_other_items(self):
		"""RTV-49: up, down and to zero, always in one document with an ordinary item."""
		for number, (counted, ordinary) in enumerate((("12", "42"), ("8", "41"), ("0", "40")), start=1):
			if number == 1:
				self._open((FREE, "10", "0"), (ITEM, "40", "12.5"))
			outcome, ack = self._count(
				number, (FREE, counted), (ITEM, ordinary), business_date=f"2026-06-1{number}"
			)
			self.assertEqual(outcome, "posted", ack)
			self.assertEqual([line["result"] for line in ack["lines"]], ["adjusted", "adjusted"])
			self.assertEqual(self._bin(FREE)[:2], (Decimal(counted), Decimal(0)))
			self.assertEqual(self._bin(ITEM)[:2], (Decimal(ordinary), Decimal(ordinary) * Decimal("12.5")))
		self._assert_only_the_opening_moved_temporary_opening("500")

	def test_a_count_line_without_a_known_cost_is_refused_alone(self):
		"""The free stock is sold out, so ERPNext no longer holds any at zero: that line alone is refused."""
		self._open((FREE, "2", "0"), (ITEM, "40", "12.5"))
		self._sell(1, FREE, "2")
		outcome, ack = self._count(1, (FREE, "3"), (ITEM, "42"))
		self.assertEqual(outcome, "posted", ack)
		refused, posted = ack["lines"]
		self.assertEqual(
			(refused["result"], refused["refusal"]["code"]), ("rejected", "no_valuation_history")
		)
		self.assertEqual(posted["result"], "adjusted")
		self.assertEqual(self._bin(FREE)[0], Decimal(0))
		self.assertEqual(self._bin(ITEM)[:2], (Decimal(42), Decimal("525")))
		again, ack2 = self._count(1, (FREE, "3"), (ITEM, "42"))
		self.assertEqual((again, ack2), (outcome, ack))

	def test_oversold_free_stock_can_be_counted_to_zero(self):
		frappe.db.set_single_value("Stock Settings", "allow_negative_stock", 1)
		self._open((FREE, "2", "0"))
		self._sell(1, FREE, "3")
		outcome, ack = self._count(1, (FREE, "0"))
		self.assertEqual(outcome, "posted", ack)
		self.assertEqual(self._bin(FREE)[:2], (Decimal(0), Decimal(0)))

	def _assert_the_free_line_is_refused_alone(self, counted):
		outcome, ack = self._count(1, (FREE, counted), (ITEM, "42"))
		self.assertEqual(
			(outcome, [x["result"] for x in ack["lines"]]), ("posted", ["rejected", "adjusted"]), ack
		)
		self.assertEqual(ack["lines"][0]["refusal"]["code"], "no_valuation_history")

	def _run_waiting_reposts(self):
		from erpnext.stock.doctype.repost_item_valuation.repost_item_valuation import repost

		for name in frappe.get_all("Repost Item Valuation", {"status": "Queued"}, pluck="name"):
			repost(frappe.get_doc("Repost Item Valuation", name))

	def test_a_cost_that_erpnext_is_still_recalculating_is_never_counted_as_zero(self):
		"""A paid receipt dated before a sale of free stock: until ERPNext's repost runs, the last ledger row still
		shows a zero rate, although 120 of value is already booked."""
		self._open((FREE, "3", "0"), (ITEM, "40", "12.5"))
		self._sell(1, FREE, "1", business_date="2026-06-03")
		# In a test ERPNext reposts at once; on a real site its background job does it later.
		with mock.patch.dict(frappe.flags, {"dont_execute_stock_reposts": True}):
			self._receive(10, 12, "2026-06-02", code=FREE)
		self._assert_the_free_line_is_refused_alone("13")
		self.assertEqual(self._bin(FREE)[0], Decimal(12))

	def test_a_waiting_recalculation_whose_values_cancel_out_is_not_counted_as_zero(self):
		"""10 bought at 12 and sold, then 5 free: value 0. Free stock dated before all of it makes FIFO move the
		120 to the stock on hand, but only once the repost runs. Then the count posts at that cost."""
		self._open((ITEM, "40", "12.5"))
		self._receive(10, 12, "2026-06-03", code=FREE)
		self._sell(1, FREE, "10", business_date="2026-06-04")
		self._receive(5, 0, "2026-06-05", code=FREE)
		with mock.patch.dict(frappe.flags, {"dont_execute_stock_reposts": True}):
			self._receive(10, 0, "2026-06-02", code=FREE)
		self._assert_the_free_line_is_refused_alone("14")
		self._run_waiting_reposts()
		self.assertEqual(self._bin(FREE)[1], Decimal(120))
		outcome, ack = self._count(2, (FREE, "14"), business_date="2026-06-11")
		self.assertEqual(outcome, "posted", ack)
		self.assertEqual(self._bin(FREE)[:2], (Decimal(14), Decimal(112)))  # 15 at 8, now 14

	def test_a_waiting_recalculation_of_another_item_also_blocks_a_zero(self):
		"""Free stock repacked from another item: a back-dated paid receipt of that item reprices both, but ERPNext
		queues a repost for the other item only."""
		self._receive(10, 0, "2026-06-02")
		repack = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"stock_entry_type": "Repack",
				"company": self.company,
				"set_posting_time": 1,
				"posting_date": "2026-06-03",
				"posting_time": "08:00:00",
				"items": [
					{
						"item_code": ITEM,
						"qty": 10,
						"s_warehouse": self.warehouse,
						"allow_zero_valuation_rate": 1,
					},
					{
						"item_code": FREE,
						"qty": 10,
						"t_warehouse": self.warehouse,
						"is_finished_item": 1,
					},
				],
			}
		)
		repack.insert(ignore_permissions=True)
		repack.submit()
		self.assertEqual(self._bin(FREE)[:2], (Decimal(10), Decimal(0)))
		with mock.patch.dict(frappe.flags, {"dont_execute_stock_reposts": True}):
			self._receive(10, 12, "2026-06-01")
		self.assertFalse(frappe.db.exists("Repost Item Valuation", {"item_code": FREE}))
		outcome, ack = self._count(1, (FREE, "9"))
		self.assertEqual(outcome, "permanently_rejected", ack)
		self.assertEqual(ack["lines"][0]["refusal"]["code"], "no_valuation_history")
		self._run_waiting_reposts()
		self.assertEqual(self._bin(FREE)[1], Decimal(120))
