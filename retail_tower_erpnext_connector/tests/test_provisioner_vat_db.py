# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1688 (W10 I-9a) — the VAT 14% step on a real ERPNext v16 site (bench lane).

The frappe-free tests in ``tests/provisioner/test_vat.py`` prove the plan/diff. This module applies
``site_ops.ensure_vat`` on the bench site and proves:

* the step is idempotent: a second run with the same switch applies nothing, and ``inspect`` reports
  nothing pending;
* (RTV-109) a chart whose *Duties and Taxes* group has another name gets the step too;
* the switch is the template's ``disabled`` flag, and it starts off;
* (RT-1694) a fenced write records the revision next to the switch, and an older or equal revision
  changes nothing;
* ERPNext's own tax engine, with the created template, keeps the grand total equal to the sum of the
  VAT-inclusive line amounts (the POS total) and splits it into net + 14% VAT, for odd amounts and
  several lines. This is the official-capability proof the posting slice relies on. ERPNext rounds the
  net line by line, so net + VAT can be a cent off the total; on submit that cent is booked to the
  Company's Round Off account (RTV-117).

Isolation: everything runs inside the test transaction with ``frappe.flags.rt_provisioner_no_commit``
and is rolled back in cleanup. Runs only on a bench (``bench run-tests``); otherwise it skips.
"""

import unittest
from decimal import Decimal

try:
	import frappe
except ImportError:  # the frappe-free unit-test environment
	frappe = None

from retail_tower_erpnext_connector.provisioner import vat

from .test_provisioner_site_ops_db import WIZARD_ARGS

NO_COMMIT = "rt_provisioner_no_commit"
ITEM = "RT1688-VAT-ITEM"
CUSTOMER = "RT1688 VAT bench customer"


def _connected_site() -> bool:
	return frappe is not None and bool(getattr(getattr(frappe, "local", None), "site", None))


def _posting_company() -> str:
	"""The company the Connector posts on: Global Defaults ``default_company`` (the glue's choice), else the
	site's only Company. Earlier bench tests may leave ERPNext's own test Companies behind, so "exactly one
	Company" is not a safe precondition; the companies are printed when it falls back, for the CI log."""
	companies = frappe.get_all("Company", pluck="name")
	default = frappe.db.get_single_value("Global Defaults", "default_company")
	if default:
		if len(companies) != 1:
			print(f"RT-1688 bench: posting on the default company {default!r} of {sorted(companies)}")
		return default
	if len(companies) != 1:
		raise AssertionError(f"no default company and {len(companies)} companies: {sorted(companies)}")
	return companies[0]


class TestProvisionerVat(unittest.TestCase):
	def setUp(self):
		if not _connected_site():
			self.skipTest("needs a bench site with the app installed (bench run-tests)")
		print(f"RT-1688 bench: {self.id()} runs")
		from retail_tower_erpnext_connector.provisioner import site_ops

		self.ops = site_ops
		if not self.ops.inspect()["setup_complete"]:
			self.ops.setup_wizard(WIZARD_ARGS)  # not undoable: only on a site that is not set up yet
		self.company = _posting_company()
		frappe.flags[NO_COMMIT] = True
		self.addCleanup(self._rollback)

	def _rollback(self):
		frappe.set_user("Administrator")
		frappe.flags.pop(NO_COMMIT, None)
		frappe.db.rollback()
		frappe.clear_cache()

	def _state(self):
		"""``inspect``'s VAT block (it reports one only on a one-Company site), else the same reader."""
		return self.ops.inspect().get("vat") or self.ops._vat_state(self.company)

	def _ensure(self, registered):
		return self.ops.ensure_vat({"company": self.company, "registered": registered})

	# --- the step ----------------------------------------------------------------------------------

	def test_the_first_run_applies_and_a_second_run_applies_nothing(self):
		first = self._ensure(False)
		self.assertEqual(first["version"], vat.VERSION)
		self.assertEqual(self._ensure(False)["applied"], [])
		state = self._state()
		self.assertEqual(state["pending"], [])
		self.assertFalse(state["registered"])

	def test_a_chart_in_another_language_gets_the_step_and_keeps_it(self):
		"""RTV-109: ERPNext names the group in the site's language; a Tax group added later changes nothing."""
		group = self.ops.observe_vat(self.company).parent_account
		if frappe.db.get_value("Account", group, "account_name") == vat.PARENT_ACCOUNT_NAME:
			frappe.db.set_value("Account", group, "account_name", "الرسوم والضرائب")
		self._ensure(True)
		self.assertEqual(self.ops.observe_vat(self.company).account_parent, group)
		frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": "RTV-109 other taxes",
				"company": self.company,
				"parent_account": frappe.db.get_value("Account", group, "parent_account"),
				"is_group": 1,
				"account_type": "Tax",
			}
		).insert(ignore_permissions=True)
		self.assertEqual(self._ensure(True)["applied"], [])
		self.assertEqual(self._state()["pending"], [])

	def test_the_created_pieces_have_the_planned_shape(self):
		self._ensure(False)
		o = self.ops.observe_vat(self.company)
		self.assertTrue(o.account_is_tax)
		self.assertEqual(o.sales_rows, vat.wanted_sales_rows(o.account))
		self.assertEqual(o.exempt_rows, vat.wanted_exempt_rows(o.account))
		self.assertEqual(o.zero_rows, vat.wanted_zero_rows(o.account))
		self.assertTrue(o.sales_template_disabled, "the switch must start off")
		root = frappe.db.get_value("Account", o.account, "root_type")
		self.assertEqual(root, "Liability")
		# Version 2 (RT-1692): the purchase side.
		self.assertTrue(o.input_account_is_tax)
		self.assertEqual(o.purchase_rows, vat.wanted_purchase_rows(o.input_account))
		self.assertNotEqual(o.input_account, o.account)

	def test_the_switch_turns_on_and_off_and_nothing_else_changes(self):
		self._ensure(False)
		on = self._ensure(True)
		self.assertEqual(on["applied"], [f"enable_sales_template:{vat.SALES_TEMPLATE_TITLE}"])
		self.assertTrue(self._state()["registered"])
		self.assertEqual(self._ensure(True)["applied"], [])
		off = self._ensure(False)
		self.assertEqual(off["applied"], [f"disable_sales_template:{vat.SALES_TEMPLATE_TITLE}"])

	# --- RTV-134: the line templates (version 3) ----------------------------------------------------

	def _as_version_2(self):
		"""The site as version 2 left it: no zero-rated template, and an exempt one at 0%."""
		self._ensure(False)
		o = self.ops.observe_vat(self.company)
		frappe.delete_doc("Item Tax Template", o.zero_template, force=True, ignore_permissions=True)
		doc = frappe.get_doc("Item Tax Template", o.exempt_template)
		doc.set("taxes", [{"tax_type": o.account, "tax_rate": 0, "not_applicable": 0}])
		doc.save(ignore_permissions=True)
		return o

	def test_a_version_2_site_is_brought_up_to_date(self):
		o = self._as_version_2()
		self.assertEqual(
			self._ensure(False)["applied"],
			[f"set_exempt_rows:{o.exempt_template}", f"create_zero_template:{vat.ZERO_TEMPLATE_TITLE}"],
		)
		after = self.ops.observe_vat(self.company)
		self.assertEqual(after.zero_rows, vat.wanted_zero_rows(o.account))
		self.assertEqual(after.exempt_rows, vat.wanted_exempt_rows(o.account))
		self.assertEqual(self._ensure(False)["applied"], [])

	def test_a_wrong_template_in_use_is_reported_and_vat_does_not_go_on(self):
		o = self._as_version_2()
		item = frappe.get_doc("Item", self._item())
		item.append("taxes", {"item_tax_template": o.exempt_template})
		item.save(ignore_permissions=True)
		self._ensure(False)
		self.assertEqual(self._state()["lineTemplates"], [f"in_use:{o.exempt_template}"])
		rate = frappe.db.get_value(
			"Item Tax Template Detail", {"parent": o.exempt_template}, "not_applicable"
		)
		self.assertEqual(rate, 0)  # not rewritten under the Item that uses it
		with self.assertRaises(Exception) as caught:
			self._ensure(True)
		self.assertIn(o.exempt_template, str(caught.exception))
		self.assertFalse(self._state()["registered"])

	def test_a_retitled_template_does_not_keep_vat_from_going_off(self):
		self._ensure(True)
		o = self.ops.observe_vat(self.company)
		for name in (o.zero_template, o.exempt_template):
			frappe.db.set_value("Item Tax Template", name, "title", f"Edited {name}")
		applied = self._ensure(False)["applied"]
		self.assertFalse(self._state()["registered"])
		failed = [a for a in applied if a.startswith("failed:") and a.endswith(":DuplicateEntryError")]
		self.assertEqual(len(failed), 2, applied)

	# --- RT-1694: the fenced switch ------------------------------------------------------------------

	REV_1 = "01900000-0000-7000-8000-000000000001"
	REV_2 = "01900000-0000-7000-8000-000000000002"

	def _fenced(self, registered, revision_id):
		return self.ops.ensure_vat(
			{"company": self.company, "registered": registered, "revision_id": revision_id}
		)

	def test_a_fenced_write_records_the_revision_and_an_older_one_changes_nothing(self):
		frappe.db.set_default(vat.RECORD_KEY, "")  # this test's own starting point: no record
		self._fenced(True, self.REV_2)
		state = self._state()
		self.assertTrue(state["registered"])
		self.assertEqual(state["recorded"], {"revisionId": self.REV_2, "registered": True})
		older = self._fenced(False, self.REV_1)
		self.assertEqual(older["applied"], ["fenced:older_revision"])
		self.assertTrue(self._state()["registered"])
		same = self._fenced(False, self.REV_2)
		self.assertEqual(same["applied"], ["fenced:older_revision"])
		self.assertEqual(self._state()["recorded"], {"revisionId": self.REV_2, "registered": True})

	# --- the official tax engine with this template --------------------------------------------------

	def _item(self):
		if not frappe.db.exists("Item", ITEM):
			frappe.get_doc(
				{
					"doctype": "Item",
					"item_code": ITEM,
					"item_name": ITEM,
					"item_group": frappe.db.get_value("Item Group", {"is_group": 0}),
					"stock_uom": "Nos",
					"is_stock_item": 0,
				}
			).insert(ignore_permissions=True)
		return ITEM

	def _customer(self):
		name = frappe.db.get_value("Customer", {"customer_name": CUSTOMER})
		if name:
			return name
		doc = frappe.get_doc(
			{
				"doctype": "Customer",
				"customer_name": CUSTOMER,
				"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}),
			}
		).insert(ignore_permissions=True)
		return doc.name

	def _computed_invoice(self, lines):
		"""An unsaved Sales Invoice with the template, totals computed by ERPNext itself."""
		o = self.ops.observe_vat(self.company)
		doc = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"company": self.company,
				"customer": self._customer(),
				"currency": frappe.db.get_value("Company", self.company, "default_currency"),
				"disable_rounded_total": 1,
				"ignore_pricing_rule": 1,
				"taxes_and_charges": o.sales_template,
				"items": [
					{"item_code": self._item(), "qty": qty, "rate": rate, "price_list_rate": rate}
					for qty, rate in lines
				],
				"taxes": [
					{**row, "description": vat.ROW_DESCRIPTION}
					for row in (
						{
							"charge_type": r.charge_type,
							"account_head": r.account_head,
							"rate": r.rate,
							"included_in_print_rate": 1,
						}
						for r in o.sales_rows
					)
				],
			}
		)
		doc.set_missing_values()
		doc.calculate_taxes_and_totals()
		return doc

	def _supplier(self):
		name = "RT1692 VAT bench supplier"
		if not frappe.db.exists("Supplier", name):
			frappe.get_doc(
				{
					"doctype": "Supplier",
					"supplier_name": name,
					"supplier_group": frappe.db.get_value("Supplier Group", {"is_group": 0}),
				}
			).insert(ignore_permissions=True)
		return name

	def test_input_vat_is_added_on_top_of_the_net_cost(self):
		"""RT-1692: ERPNext's engine with the purchase template adds 14% on the net supplier cost."""
		self._ensure(False)
		o = self.ops.observe_vat(self.company)
		cases = [[(1, "100.00")], [(3, "10.49")], [(2, "9.99"), (1, "1234.57"), (7, "0.33")]]
		for lines in cases:
			with self.subTest(lines=lines):
				doc = frappe.get_doc(
					{
						"doctype": "Purchase Invoice",
						"company": self.company,
						"supplier": self._supplier(),
						"currency": frappe.db.get_value("Company", self.company, "default_currency"),
						"disable_rounded_total": 1,
						"ignore_pricing_rule": 1,
						"taxes_and_charges": o.purchase_template,
						"items": [
							{"item_code": self._item(), "qty": qty, "rate": rate, "price_list_rate": rate}
							for qty, rate in lines
						],
						"taxes": [
							{
								"category": "Total",
								"add_deduct_tax": "Add",
								"charge_type": r.charge_type,
								"account_head": r.account_head,
								"rate": r.rate,
								"included_in_print_rate": 0,
								"description": vat.ROW_DESCRIPTION,
							}
							for r in o.purchase_rows
						],
					}
				)
				doc.set_missing_values()
				doc.calculate_taxes_and_totals()
				net = sum(Decimal(rate) * qty for qty, rate in lines)
				self.assertEqual(Decimal(str(doc.net_total)).quantize(Decimal("0.01")), net)
				tax = Decimal(str(doc.total_taxes_and_charges)).quantize(Decimal("0.01"))
				self.assertLessEqual(abs(tax - (net * 14 / 100).quantize(Decimal("0.01"))), Decimal("0.01"))
				grand = Decimal(str(doc.grand_total)).quantize(Decimal("0.01"))
				self.assertEqual(grand, net + tax)
				print(f"RT-1692 bench purchase VAT: net={net} tax={tax} grand={grand}")

	def test_included_vat_keeps_the_grand_total_equal_to_the_pos_total(self):
		"""The customer pays the POS total and the VAT booked is the VAT included in it. ERPNext rounds
		the net of each line on its own, so net + VAT can be a cent off; that cent goes to Round Off.
		The figures are ERPNext's own. No accountant has ruled on this rounding yet (RTV-117): if one
		asks for another rule, it is a posting change and these figures change with it."""
		self._ensure(True)
		cases = [  # lines, net, VAT, cent booked to Round Off
			([(1, "114.00")], "100.00", "14.00", "0.00"),
			([(3, "10.49")], "27.61", "3.86", "0.00"),
			([(1, "0.01")], "0.01", "0.00", "0.00"),
			([(2, "9.99"), (1, "1234.57"), (7, "0.33")], "1102.52", "154.35", "0.01"),
		]
		cent = Decimal("0.01")
		for lines, net, tax, rounded in cases:
			with self.subTest(lines=lines):
				pos_total = sum(Decimal(rate) * qty for qty, rate in lines)
				self.assertEqual(Decimal(tax), (pos_total * 14 / 114).quantize(cent))
				self.assertEqual(Decimal(net) + Decimal(tax) - pos_total, Decimal(rounded))
				doc = self._computed_invoice(lines)
				doc.insert(ignore_permissions=True)
				doc.submit()
				self.assertEqual(Decimal(str(doc.grand_total)).quantize(cent), pos_total)
				self.assertEqual(Decimal(str(doc.net_total)).quantize(cent), Decimal(net))
				self.assertEqual(Decimal(str(doc.total_taxes_and_charges)).quantize(cent), Decimal(tax))
				gl = frappe.get_all(
					"GL Entry",
					filters={"voucher_no": doc.name, "is_cancelled": 0},
					fields=["account", "debit", "credit"],
				)
				booked = {}  # account -> debit less credit
				for entry in gl:
					amount = Decimal(str(entry.debit)) - Decimal(str(entry.credit))
					booked[entry.account] = booked.get(entry.account, Decimal(0)) + amount
				round_off = frappe.db.get_value("Company", self.company, "round_off_account")
				self.assertEqual(sum(booked.values()), 0)
				self.assertEqual(booked.get(self.ops.observe_vat(self.company).account, 0), -Decimal(tax))
				self.assertEqual(booked.get(round_off, 0), Decimal(rounded))
