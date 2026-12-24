# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-122 bench evidence: ERPNext's own refusals get the right reason in English and in Arabic.

ERPNext answers in the language of the user the job runs as. Each test makes a real ERPNext v16 site refuse a real
document, once in each language, and reads the reason the Connector would report:

* a date in no fiscal year, closed books, a closed accounting period, a frozen accounts date, a frozen account and a
  frozen stock date are ``closed_period``;
* a back-dated document without the permission is ``back_dated_permission``;
* a missing cost is ``no_valuation_history``;
* the comment ERPNext leaves when a queued submit fails is found, also by a reader in another language.

Isolation as in ``test_purchase_receipt_db``: the test transaction with ``frappe.db.commit`` patched to a no-op,
rolled back in cleanup. Runs only on a bench (``bench --site <site> run-tests``); without a connected site it skips.
"""

import functools
import unittest
from unittest import mock

try:
	import frappe
except ImportError:  # the frappe-free unit-test environment
	frappe = None

ITEM = "RTV122-TEA"
NEW_ITEM = "RTV122-NEW"
ROLE = "RTV122 Back Dater"
LANGUAGES = {"en": "Action Failed", "ar": "فشل العمل"}


def _connected_site() -> bool:
	return frappe is not None and bool(getattr(getattr(frappe, "local", None), "site", None))


class TestPostingLanguageOnBench(unittest.TestCase):
	def setUp(self):
		if not _connected_site():
			self.skipTest("needs a bench site with the app installed (bench run-tests)")
		from retail_tower_erpnext_connector.provisioner import site_ops
		from retail_tower_erpnext_connector.tests.bench_support import (
			ensure_arabic_translations,
			ensure_fiscal_year,
		)
		from retail_tower_erpnext_connector.tests.test_provisioner_site_ops_db import WIZARD_ARGS

		if not site_ops.inspect()["setup_complete"]:
			site_ops.setup_wizard(WIZARD_ARGS)  # not undoable: only on a site that is not set up yet
		companies = frappe.get_all("Company", pluck="name")
		if len(companies) != 1:
			self.skipTest("the site does not have exactly one Company")
		self.company = companies[0]
		ensure_arabic_translations()
		self.addCleanup(setattr, frappe.local, "lang", frappe.local.lang)
		self.addCleanup(frappe.clear_cache)
		self.addCleanup(frappe.db.rollback)
		patcher = mock.patch.object(frappe.db, "commit", lambda *args, **kwargs: None)
		patcher.start()
		self.addCleanup(patcher.stop)
		self.today = frappe.utils.today()
		self.yesterday = frappe.utils.add_days(self.today, -1)
		for year in {self.today[:4], self.yesterday[:4]}:  # on 1 January they differ
			ensure_fiscal_year(int(year))
		self.warehouse = self._first("Warehouse", {"company": self.company, "is_group": 0})
		for code in (ITEM, NEW_ITEM):
			frappe.get_doc(
				{
					"doctype": "Item",
					"item_code": code,
					"item_name": code,
					"item_group": self._first("Item Group", {"is_group": 0}),
					"stock_uom": "Nos",
					"is_stock_item": 1,
				}
			).insert(ignore_permissions=True, set_name=code)
		self._port().submit(self._count(self.today, valuation_rate=5))

	def _first(self, doctype, filters):
		return frappe.get_all(doctype, filters=filters, pluck="name", order_by="name asc", limit=1)[0]

	def _port(self):
		from retail_tower_erpnext_connector.connector.posting.frappe_count_port import FrappeCountPort

		return FrappeCountPort()

	def _count(self, date, item=ITEM, qty=7, **row):
		return {
			"doctype": "Stock Reconciliation",
			"purpose": "Stock Reconciliation",
			"company": self.company,
			"set_posting_time": 1,
			"posting_date": date,
			"posting_time": "00:00:01",
			"expense_account": self._first("Account", {"company": self.company, "account_type": "Temporary"}),
			"items": [{"item_code": item, "warehouse": self.warehouse, "qty": qty, **row}],
		}

	def _journal(self, date):
		accounts = [
			self._first("Account", {"company": self.company, "is_group": 0, **filters})
			for filters in (
				{"account_type": "Cash"},
				{"root_type": "Equity", "account_type": ["!=", "Temporary"]},
			)
		]
		return {
			"doctype": "Journal Entry",
			"company": self.company,
			"posting_date": date,
			"accounts": [
				{"account": accounts[0], "debit_in_account_currency": 10},
				{"account": accounts[1], "credit_in_account_currency": 10},
			],
		}

	def _assert_refused(self, code, english, payload, port=None):
		from retail_tower_erpnext_connector.connector.posting.count_flow import CountRefused

		said = set()
		for lang in LANGUAGES:
			with self.subTest(lang=lang):
				frappe.local.lang = lang
				with self.assertRaises(CountRefused) as caught:
					(port or self._port()).submit(payload)
				print(f"RTV-122 bench {lang}: {caught.exception.code} <- {caught.exception.message}")
				self.assertEqual(caught.exception.code, code, caught.exception.message)
				self.assertEqual(
					frappe.local.lang, lang
				)  # the site's language, for the text on later documents
				said.add(caught.exception.message)
		self.assertEqual(len(said), 2, said)  # ERPNext did answer in two languages
		self.assertTrue(any(english in message for message in said), said)

	def test_a_date_in_no_fiscal_year_is_a_closed_period(self):
		self._assert_refused(
			"closed_period", "in any active Fiscal Year", self._count("1999-01-01", valuation_rate=5)
		)

	def test_a_date_in_no_fiscal_year_is_a_closed_period_for_an_opening_too(self):
		from retail_tower_erpnext_connector.connector.posting.frappe_opening_port import FrappeOpeningPort
		from retail_tower_erpnext_connector.provisioner import site_ops

		site_ops.ensure_opening_writer({"company": self.company})
		opening = self._count("1999-01-01", valuation_rate=5)
		self._assert_refused("closed_period", "in any active Fiscal Year", opening, FrappeOpeningPort())

	def test_closed_books_are_a_closed_period(self):
		voucher = frappe.get_doc(
			{
				"doctype": "Period Closing Voucher",
				"company": self.company,
				"docstatus": 1,
				"period_end_date": self.yesterday,
				"transaction_date": self.yesterday,
			}
		)
		voucher.name = "RTV122-PCV"
		voucher.db_insert()  # the closed state itself, without the closing run
		self._assert_refused("closed_period", "Books have been closed", self._journal(self.yesterday))

	def test_a_closed_accounting_period_is_a_closed_period(self):
		frappe.get_doc(
			{
				"doctype": "Accounting Period",
				"period_name": "RTV122",
				"company": self.company,
				"start_date": self.yesterday,
				"end_date": self.yesterday,
				"closed_documents": [{"document_type": "Journal Entry", "closed": 1}],
			}
		).insert(ignore_permissions=True)
		self._assert_refused(
			"closed_period", "within the closed Accounting Period", self._journal(self.yesterday)
		)

	def test_a_frozen_accounts_date_is_a_closed_period(self):
		frappe.db.set_value("Company", self.company, "accounts_frozen_till_date", self.yesterday)
		self._assert_refused(
			"closed_period", "not authorized to add or update entries before", self._journal(self.yesterday)
		)

	def test_a_frozen_account_is_a_closed_period(self):
		journal = self._journal(self.today)
		frappe.db.set_value("Account", journal["accounts"][0]["account"], "freeze_account", "Yes")
		self._assert_refused("closed_period", "is frozen", journal)

	def test_a_frozen_stock_date_is_a_closed_period(self):
		frappe.db.set_single_value("Stock Settings", "stock_frozen_upto", self.yesterday)
		self._assert_refused(
			"closed_period", "Stock transactions before", self._count(self.yesterday, valuation_rate=5)
		)

	def test_a_missing_back_dated_permission_says_so(self):
		frappe.get_doc({"doctype": "Role", "role_name": ROLE}).insert(ignore_permissions=True)
		frappe.get_doc(
			{
				"doctype": "User",
				"email": "rtv122@example.invalid",
				"first_name": "RTV122",
				"send_welcome_email": 0,
				"roles": [{"role": ROLE}],
			}
		).insert(ignore_permissions=True)
		frappe.db.set_single_value(
			"Stock Settings", "role_allowed_to_create_edit_back_dated_transactions", ROLE
		)
		self._assert_refused(
			"back_dated_permission",
			"not authorized to make/edit Stock Transactions",
			self._count(self.yesterday, valuation_rate=5),
		)

	def test_a_missing_cost_says_so(self):
		self._assert_refused(
			"no_valuation_history", "Valuation Rate required", self._count(self.today, item=NEW_ITEM)
		)
		receipt = {
			"doctype": "Stock Entry",
			"stock_entry_type": "Material Receipt",
			"company": self.company,
			"items": [{"item_code": NEW_ITEM, "qty": 1, "t_warehouse": self.warehouse}],
		}
		self._assert_refused("no_valuation_history", "Valuation Rate for the Item", receipt)

	def test_the_comment_of_a_failed_queued_submit_is_found_in_either_language(self):
		from frappe.model.document import execute_action

		frappe.db.set_single_value("Stock Settings", "stock_frozen_upto", self.yesterday)
		for lang, label in LANGUAGES.items():
			with self.subTest(lang=lang):
				frappe.db.set_value("User", frappe.session.user, "language", lang)
				frappe.local.lang = lang
				frappe.clear_messages()
				key = {"rt_source_system": "rtv122-bench-test", "rt_external_id": f"count:{lang}"}
				draft = frappe.get_doc({**self._count(self.yesterday, valuation_rate=5), **key}).insert()
				# What the worker runs for a document of more than 100 rows. The worker finds the draft committed; here
				# its rollback must stop at the draft.
				frappe.db.savepoint("rtv122_draft")
				to_draft = functools.partial(frappe.db.rollback, save_point="rtv122_draft")
				with mock.patch.object(frappe.db, "rollback", to_draft):
					execute_action(draft.doctype, draft.name, "_submit")
				frappe.local.lang = "en"
				(existing,) = self._port().existing_documents(*key.values())
				found = existing.failure
				print(f"RTV-122 bench {lang}: {found}")
				self.assertTrue(found and found.startswith(f"{label}<br><br>"), found)
