# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-147: item setup on a REAL ERPNext v16 site, through the scheduled tick with a stand-in for Backend-Core.

* the product reference field and its unique index are there, and ERPNext itself refuses a second Item with it;
* a look writes nothing; a create makes exactly one Item, and a repeated request finds that Item;
* an Item that shares a barcode, the SKU or the name is reported and never changed, and no second Item is made;
* what stands in the way (unit, tax on the group or above it, batches switched off, a taken code) creates nothing;
* a created Item with an opening cost sells, and the cost of goods is that cost.

Isolation as in ``test_rtv31_opening_then_trade_db``: ``frappe.db.commit`` is a no-op and everything is rolled back.
Two workers at once need real commits, so this module cannot show them; the unique index is what decides there.
Runs only on a bench (``bench --site <site> run-tests``); without a connected site it skips.
"""

import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest import mock

try:
	import frappe
except ImportError:  # the frappe-free unit-test environment
	frappe = None

from retail_tower_erpnext_connector.connector.item_setup import contracts as c
from retail_tower_erpnext_connector.connector.item_setup.transport import RECORDED, ReportResult

PRODUCT = "0d314700-0000-7000-8000-000000000001"
OTHER = "0d314700-0000-7000-8000-000000000002"
REQUEST = "0d314700-0000-7000-8000-0000000000aa"
CODE = f"RT-{PRODUCT}"
NAME = "RTV147 شاي أسود 250 جم"
BARCODE = "RTV147-6221"
FIELD = "rt_product_ref"


def _connected_site() -> bool:
	return frappe is not None and bool(getattr(getattr(frappe, "local", None), "site", None))


def _barcode(value, tenant_wide=True):
	return {"type": "barcode", "value": value, "tenantWide": tenant_wide}


def _line(product=PRODUCT, **changes):
	line = {
		"productRef": product,
		"itemCode": f"RT-{product}",
		"name": NAME,
		"identifiers": [_barcode(BARCODE)],
		"trackingMode": "none",
		"unit": {"name": "RTV147 each", "sameAs": []},
	}
	return line | changes


class _BackendCore:
	def __init__(self, kind, lines):
		self.request = c.parse_request(
			{
				"kind": kind,
				"requestRef": REQUEST,
				"expiresAt": (datetime.now(UTC) + timedelta(minutes=10)).isoformat(),
				"lines": lines,
			}
		)
		self.reports = []

	def pull_request(self):
		return self.request

	def report(self, _ref, body):
		self.reports.append(body)
		return ReportResult(RECORDED)


class TestItemSetupOnBench(unittest.TestCase):
	def setUp(self):
		if not _connected_site():
			self.skipTest("needs a bench site with the app installed (bench run-tests)")
		from retail_tower_erpnext_connector.provisioner import site_ops
		from retail_tower_erpnext_connector.tests.test_provisioner_site_ops_db import WIZARD_ARGS

		if not site_ops.inspect()["setup_complete"]:
			site_ops.setup_wizard(WIZARD_ARGS)  # not undoable: only on a site that is not set up yet
		self.addCleanup(frappe.clear_cache)
		self.addCleanup(frappe.db.rollback)
		patcher = mock.patch.object(frappe.db, "commit", lambda *args, **kwargs: None)
		patcher.start()
		self.addCleanup(patcher.stop)
		settings = frappe.get_doc("Connector Settings")
		settings.append("uom_map", {"dp2_unit": "RTV147 each", "erpnext_uom": "Nos"})
		settings.append("uom_map", {"dp2_unit": "RTV147 kilo", "erpnext_uom": "Kg"})
		settings.flags.ignore_mandatory = True
		settings.save(ignore_permissions=True)
		self.top = frappe.db.get_value("Item Group", {"is_group": 1, "parent_item_group": ["is", "not set"]})
		self.parent = self._group("RTV147 Parent", self.top, is_group=1)
		self.group = self._group("RTV147 Goods", self.parent)
		self._setting("item_group", self.group)
		self._setting("enable_serial_and_batch_no_for_item", 0)

	# ------------------------------------------------------------------ site fixtures (rolled back)

	def _group(self, name, parent, is_group=0):
		values = {"item_group_name": name, "parent_item_group": parent, "is_group": is_group}
		return frappe.get_doc({"doctype": "Item Group", **values}).insert(ignore_permissions=True).name

	def _setting(self, field, value):
		frappe.db.set_single_value("Stock Settings", field, value)
		frappe.clear_document_cache("Stock Settings", "Stock Settings")

	def _tax_on(self, group):
		company = frappe.db.get_value("Company", {}, "name")
		account = frappe.db.get_value("Account", {"company": company, "account_type": "Tax", "is_group": 0})
		template = frappe.get_doc(
			{
				"doctype": "Item Tax Template",
				"title": "RTV147",
				"company": company,
				"taxes": [{"tax_type": account, "tax_rate": 14}],
			}
		).insert(ignore_permissions=True)
		doc = frappe.get_doc("Item Group", group)
		doc.append("taxes", {"item_tax_template": template.name})
		doc.save(ignore_permissions=True)

	def _item(self, code, **changes):
		values = {"item_code": code, "item_name": code, "item_group": self.group, "stock_uom": "Nos"}
		return frappe.get_doc({"doctype": "Item", **values, **changes}).insert(
			ignore_permissions=True, set_name=code
		)

	# ------------------------------------------------------------------ one tick

	def _tick(self, kind, *lines):
		from retail_tower_erpnext_connector.connector.item_setup import poller

		backend = _BackendCore(kind, list(lines))
		with (
			mock.patch.object(poller, "_build_client", lambda _request_id: backend),
			# the tick closes its read transaction with a rollback; here it would undo the test's own rows
			mock.patch.object(frappe.db, "rollback", self._rollback_to_savepoint_only),
		):
			poller.run_item_setup_poll()
		(report,) = backend.reports
		self.assertEqual(report["outcome"], "completed", report)
		return report["lines"]

	@staticmethod
	def _rollback_to_savepoint_only(*, save_point=None):
		if save_point:
			frappe.db.sql(f"rollback to savepoint {save_point}")

	def _one(self, kind, line):
		(result,) = self._tick(kind, line)
		return result

	def _held(self, reason, line, kind="create"):
		before = frappe.db.count("Item")
		self.assertEqual(
			self._one(kind, line), {"productRef": line["productRef"], "result": "held", "reason": reason}
		)
		self.assertEqual(frappe.db.count("Item"), before)
		self.assertFalse(frappe.db.exists("Item Barcode", {"barcode": BARCODE, "parent": line["itemCode"]}))

	# ------------------------------------------------------------------ tests

	def test_the_field_and_its_unique_index_are_installed(self):
		from retail_tower_erpnext_connector.connector.item_setup import frappe_glue

		self.assertTrue(frappe_glue.is_ready())
		self._item("RTV147-A", **{FIELD: PRODUCT})
		self._item("RTV147-B")  # Items without a reference never collide
		self._item("RTV147-C")
		frappe.db.savepoint("rtv147")
		with self.assertRaises(frappe.UniqueValidationError):
			self._item("RTV147-D", **{FIELD: PRODUCT})
		frappe.db.rollback(save_point="rtv147")

	def test_a_look_writes_nothing(self):
		before = frappe.db.count("Item")
		self.assertEqual(self._one("look", _line()), {"productRef": PRODUCT, "result": "none"})
		self.assertEqual(frappe.db.count("Item"), before)

	def test_create_makes_one_item_and_a_repeat_finds_it(self):
		before = frappe.db.count("Item")
		line = _line(identifiers=[_barcode(BARCODE), _barcode("RTV147-SHOP", tenant_wide=False)])
		first = self._one("create", line)
		self.assertEqual((first["result"], first["createdNow"]), ("own_item", True))
		self.assertEqual(
			first["item"],
			{
				"itemCode": CODE,
				"itemName": NAME,
				"stockUnit": "Nos",
				"disabled": False,
				"isStockItem": True,
				"isTemplate": False,
				"isFixedAsset": False,
				"hasBatchNo": False,
				"hasSerialNo": False,
				"hasExpiryDate": False,
				"itemProductRef": PRODUCT,
			},
		)
		self.assertEqual(self._one("create", line), first | {"createdNow": False})
		self.assertEqual(frappe.db.count("Item"), before + 1)
		doc = frappe.get_doc("Item", CODE)
		self.assertEqual([row.barcode for row in doc.barcodes], [BARCODE])  # one shop's own barcode stays out
		self.assertEqual((doc.item_group, doc.taxes, doc.valuation_rate), (self.group, [], 0))
		self.assertFalse(frappe.db.exists("Item Price", {"item_code": CODE}))
		self.assertFalse(frappe.db.exists("Bin", {"item_code": CODE}))

	def test_the_code_is_ours_on_a_site_that_names_items_by_a_series(self):
		frappe.db.set_default("item_naming_by", "Naming Series")
		values = {"item_name": "RTV147 series", "item_group": self.group, "stock_uom": "Nos"}
		by_hand = frappe.get_doc({"doctype": "Item", **values}).insert(ignore_permissions=True)
		self.assertRegex(by_hand.name, r"^STO-ITEM-")
		result = self._one("create", _line())
		self.assertEqual((result["result"], result["item"]["itemCode"]), ("own_item", CODE))

	def test_a_long_or_html_like_name_is_kept(self):
		name = "RTV147 <b>كبير</b> & <script>x</script> " + "ط" * 200
		result = self._one("create", _line(name=name))
		self.assertEqual(result["result"], "own_item", result)
		doc = frappe.get_doc("Item", CODE)
		self.assertLessEqual(len(doc.item_name), 140)
		self.assertNotIn("<script", doc.item_name)
		self.assertNotIn("<script", doc.description)
		self.assertIn("ط" * 200, doc.description)

	def test_an_item_that_may_be_the_product_is_reported_and_not_changed(self):
		for key, values, line in (
			("barcode", {"barcodes": [{"barcode": BARCODE, "uom": "Nos"}]}, _line()),
			("barcode", {"barcodes": [{"barcode": BARCODE}]}, _line(identifiers=[_barcode(BARCODE, False)])),
			("sku", {}, _line(identifiers=[{"type": "sku", "value": "RTV147-OLD", "tenantWide": True}])),
			("name", {"item_name": NAME}, _line()),
		):
			for kind in ("look", "create"):
				with self.subTest(key=key, kind=kind):
					frappe.db.savepoint("rtv147")
					self._item("RTV147-OLD", **values)
					before = frappe.get_doc("Item", "RTV147-OLD").as_json()
					result = self._one(kind, line)
					self.assertEqual((result["result"], result["more"]), ("candidates", False))
					(candidate,) = result["candidates"]
					self.assertEqual(candidate["matchedBy"], [key])
					self.assertEqual(candidate["item"]["itemCode"], "RTV147-OLD")
					self.assertEqual(frappe.get_doc("Item", "RTV147-OLD").as_json(), before)
					self.assertFalse(frappe.db.exists("Item", CODE))
					frappe.db.rollback(save_point="rtv147")

	def test_two_products_with_one_name_get_an_item_each(self):
		first, second = self._tick("create", _line(), _line(OTHER, identifiers=[_barcode("RTV147-6222")]))
		self.assertEqual((first["result"], second["result"]), ("own_item", "own_item"))

	def test_batches_follow_the_product_and_need_the_site_setting(self):
		line = _line(trackingMode="batch", expiryRequired=True)
		self._held("batches_not_enabled", line)
		self._setting("enable_serial_and_batch_no_for_item", 1)
		item = self._one("create", line)["item"]
		self.assertEqual(
			(item["hasBatchNo"], item["hasExpiryDate"], item["hasSerialNo"]), (True, True, False)
		)

	def test_a_unit_that_is_not_listed_or_not_clear_creates_nothing(self):
		self._held("unit_not_listed", _line(unit={"name": "RTV147 box", "sameAs": []}))
		self._held("unit_ambiguous", _line(unit={"name": "RTV147 each", "sameAs": ["RTV147 kilo"]}))

	def test_a_tax_on_the_group_creates_nothing(self):
		self._tax_on(self.group)
		self._held("item_group_has_tax", _line())
		self._held("item_group_has_tax", _line(), kind="look")

	def test_a_tax_above_the_group_creates_nothing(self):
		self._tax_on(self.parent)
		self._held("item_group_has_tax", _line())

	def test_a_tax_that_came_after_the_site_was_read_creates_nothing(self):
		from retail_tower_erpnext_connector.connector.item_setup import frappe_glue, poller

		site = frappe_glue.read_site()
		self.assertFalse(site.item_group_has_tax)
		self._tax_on(self.parent)
		with mock.patch.object(poller, "read_site", lambda: site):
			self._held("item_group_has_tax", _line())

	def test_an_item_that_could_not_be_committed_is_not_left_behind(self):
		def refuse():
			if frappe.db.exists("Item", CODE):
				raise RuntimeError("RTV147: an app's before_commit failed")

		with mock.patch.object(frappe.db, "commit", refuse):
			self._held("refused_by_erpnext", _line())
		self.assertFalse(frappe.db.exists("Item", CODE))

	def test_a_code_that_someone_else_uses_creates_nothing(self):
		self._item(CODE, item_name="RTV147 something else")
		self._held("item_code_taken", _line())

	def test_a_refusal_by_erpnext_leaves_nothing_and_the_next_line_goes_on(self):
		from erpnext.stock.doctype.item.item import Item

		validate = Item.validate

		def refuse_the_first(doc):
			validate(doc)
			if doc.name == CODE:
				frappe.throw("RTV147: a rule of this site")

		with mock.patch.object(Item, "validate", refuse_the_first):
			first, second = self._tick(
				"create", _line(), _line(OTHER, name="RTV147 B", identifiers=[_barcode("RTV147-6222")])
			)
		self.assertEqual((first["result"], first["reason"]), ("held", "refused_by_erpnext"))
		self.assertEqual(second["result"], "own_item")
		self.assertFalse(frappe.db.exists("Item", CODE))
		self.assertFalse(frappe.db.exists("Item Barcode", {"barcode": BARCODE}))

	def test_a_created_item_with_a_cost_sells_at_that_cost(self):
		from retail_tower_erpnext_connector.tests import test_rtv31_opening_then_trade_db as trading

		self.assertEqual(self._one("create", _line())["result"], "own_item")
		shop = trading.TestTradingOnOpeningStockOnBench()
		self.addCleanup(shop.doCleanups)
		shop.setUp()
		shop._open((CODE, "10", "7.00"))
		invoice = frappe.get_doc("Sales Invoice", shop._sell(1, CODE, "2"))
		self.assertEqual((invoice.docstatus, invoice.items[0].item_code), (1, CODE))
		(cost,) = frappe.db.get_all(
			"GL Entry",
			filters={"voucher_no": invoice.name, "account": shop.cogs, "is_cancelled": 0},
			pluck="debit",
		)
		self.assertEqual(Decimal(str(cost)), Decimal("14"))
