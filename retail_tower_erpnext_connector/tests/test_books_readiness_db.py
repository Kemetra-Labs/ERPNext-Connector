# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-88: what the supplier balance report says about a Company's books, on a REAL ERPNext v16 site.

The SQL of ``FrappeBalanceSource.books`` against documents that ERPNext itself submits and cancels:

* a new Company has no history; another Company's entries are not its own;
* a journal entry is history until it is cancelled, and with ERPNext's immutable ledger for good;
* goods received at zero cost are history though they write no ledger entry;
* a submitted POS Invoice counts until it is consolidated (its row is written directly: only the query is tested);
* the fiscal years are exactly those of ERPNext's own ``get_fiscal_years``;
* no default Company, or a query over its time limit, is an error and never an answer.

Isolation: the test transaction with ``frappe.db.commit`` patched to a no-op, rolled back in cleanup. Runs only on a
bench (``bench --site <site> run-tests``); without a connected site it skips.
"""

import unittest
from datetime import date
from unittest import mock

try:
	import frappe
except ImportError:  # the frappe-free unit-test environment
	frappe = None

COMPANY = "RTV88 New Shop"
ITEM = "RTV88-FREE"


def _connected_site() -> bool:
	return frappe is not None and bool(getattr(getattr(frappe, "local", None), "site", None))


class TestBooksReadinessOnBench(unittest.TestCase):
	def setUp(self):
		if not _connected_site():
			self.skipTest("needs a bench site with the app installed (bench run-tests)")
		from retail_tower_erpnext_connector.provisioner import site_ops
		from retail_tower_erpnext_connector.tests.bench_support import ensure_fiscal_year
		from retail_tower_erpnext_connector.tests.test_provisioner_site_ops_db import WIZARD_ARGS

		if not site_ops.inspect()["setup_complete"]:
			site_ops.setup_wizard(WIZARD_ARGS)  # not undoable: only on a site that is not set up yet
		self.addCleanup(frappe.clear_cache)
		self.addCleanup(frappe.db.rollback)
		patcher = mock.patch.object(frappe.db, "commit", lambda *args, **kwargs: None)
		patcher.start()
		self.addCleanup(patcher.stop)
		ensure_fiscal_year(date.today().year)
		self._company(COMPANY, "R88")
		self._default_company(COMPANY)
		frappe.clear_cache()

	# ------------------------------------------------------------------ site fixtures (rolled back)

	def _insert(self, doctype: str, **fields):
		doc = frappe.get_doc({"doctype": doctype, **fields})
		return doc.insert(ignore_permissions=True)

	def _company(self, name: str, abbr: str) -> None:
		self._insert("Company", company_name=name, abbr=abbr, default_currency="EGP", country="Egypt")

	def _default_company(self, name: str | None) -> None:
		frappe.db.set_single_value("Global Defaults", "default_company", name)

	def _journal(self, company: str = COMPANY):
		def account(root_type: str) -> str:
			return frappe.db.get_value(
				"Account",
				{
					"company": company,
					"is_group": 0,
					"root_type": root_type,
					"account_type": ["not in", ["Receivable", "Payable", "Stock"]],
				},
			)

		center = frappe.db.get_value("Company", company, "cost_center")
		lines = [
			{"account": account("Income"), "credit_in_account_currency": 100, "cost_center": center},
			{"account": account("Expense"), "debit_in_account_currency": 100, "cost_center": center},
		]
		doc = self._insert("Journal Entry", company=company, posting_date=date.today(), accounts=lines)
		doc.submit()
		return doc

	def _books(self):
		from retail_tower_erpnext_connector.connector.supplier_balance.frappe_glue import FrappeBalanceSource

		source = FrappeBalanceSource()
		source.currency()
		return source.books()

	def _live(self, table: str) -> int:
		return frappe.db.count(table, {"company": COMPANY, "is_cancelled": 0})

	# ------------------------------------------------------------------ history

	def test_a_new_company_is_empty_whatever_another_one_holds(self):
		self._company("RTV88 Old Shop", "R8O")
		self._journal("RTV88 Old Shop")
		self.assertFalse(self._books().has_history)
		self._default_company("RTV88 Old Shop")
		self.assertTrue(self._books().has_history)

	def test_a_document_is_history_until_it_is_cancelled(self):
		doc = self._journal()
		self.assertTrue(self._books().has_history)
		doc.cancel()
		self.assertGreater(frappe.db.count("GL Entry", {"company": COMPANY}), 0)
		self.assertFalse(self._books().has_history)

	def test_with_the_immutable_ledger_a_cancelled_document_stays_history(self):
		frappe.db.set_single_value("Accounts Settings", "enable_immutable_ledger", 1)
		frappe.clear_cache()
		doc = self._journal()
		doc.cancel()
		self.assertEqual(self._live("GL Entry"), 4)
		self.assertTrue(self._books().has_history)

	def test_the_immutable_ledger_setting_is_told_only_when_asked_and_never_from_the_cache(self):
		from retail_tower_erpnext_connector.connector.supplier_balance.frappe_glue import FrappeBalanceSource

		source = FrappeBalanceSource()
		source.currency()
		self.assertIsNone(source.books().immutable_ledger)
		for value in (0, 1, 0):
			frappe.db.sql(
				"""update tabSingles set value = %s
				where doctype = 'Accounts Settings' and field = 'enable_immutable_ledger'""",
				value,
			)
			self.assertIs(source.books(with_checks=True).immutable_ledger, bool(value))

	def test_goods_at_zero_cost_are_history_without_a_ledger_entry(self):
		self._insert("Item", item_code=ITEM, item_group="All Item Groups", stock_uom="Nos", is_stock_item=1)
		warehouse = frappe.db.get_value("Warehouse", {"company": COMPANY, "is_group": 0})
		line = {"item_code": ITEM, "qty": 5, "t_warehouse": warehouse, "allow_zero_valuation_rate": 1}
		doc = self._insert("Stock Entry", company=COMPANY, stock_entry_type="Material Receipt", items=[line])
		doc.submit()
		self.assertEqual((self._live("GL Entry"), self._live("Stock Ledger Entry")), (0, 1))
		self.assertTrue(self._books().has_history)
		doc.cancel()
		self.assertFalse(self._books().has_history)

	def test_a_pos_invoice_counts_until_it_is_consolidated(self):
		row = frappe.get_doc(
			{"doctype": "POS Invoice", "name": "RTV88-POS", "company": COMPANY, "docstatus": 0}
		)
		row.db_insert()
		self.assertFalse(self._books().has_history)
		frappe.db.set_value("POS Invoice", "RTV88-POS", "docstatus", 1)
		self.assertTrue(self._books().has_history)
		frappe.db.set_value("POS Invoice", "RTV88-POS", "consolidated_invoice", "SINV-RTV88")
		self.assertFalse(self._books().has_history)

	# ------------------------------------------------------------------ fiscal years

	def test_the_fiscal_years_are_those_erpnext_accepts(self):
		from erpnext.accounts.utils import get_fiscal_years

		def year(number: int, **fields) -> None:
			self._insert(
				"Fiscal Year",
				year=f"RTV88 {number}",
				year_start_date=f"{number}-01-01",
				year_end_date=f"{number}-12-31",
				**fields,
			)

		self._company("RTV88 Old Shop", "R8O")
		year(2051)
		year(2052, disabled=1)
		year(2053, companies=[{"company": "RTV88 Old Shop"}])
		year(2054, companies=[{"company": COMPANY}])
		year(2055, companies=[{"company": "RTV88 Old Shop"}, {"company": COMPANY}])
		frappe.clear_cache()
		ours = self._books().fiscal_years
		self.assertEqual([y[0].year for y in ours if y[0].year > 2050], [2055, 2054, 2051])
		theirs = {(y.year_start_date, y.year_end_date) for y in get_fiscal_years(company=COMPANY)}
		self.assertEqual(set(ours), theirs)
		self.assertEqual(ours[0], (date(2055, 1, 1), date(2055, 12, 31)))

	# ------------------------------------------------------------------ never a guess

	def test_no_default_company_is_an_error(self):
		from retail_tower_erpnext_connector.connector.supplier_balance.frappe_glue import FrappeBalanceSource

		self._default_company(None)
		source = FrappeBalanceSource()
		with self.assertRaises(ValueError):
			source.currency()
		with self.assertRaises(ValueError):
			source.books()

	def test_a_default_company_that_no_longer_exists_is_an_error(self):
		from retail_tower_erpnext_connector.connector.supplier_balance.frappe_glue import FrappeBalanceSource

		self._default_company("RTV88 Gone")
		source = FrappeBalanceSource()
		with self.assertRaises(ValueError):
			source.currency()
		with self.assertRaises(ValueError):
			source.books()

	def test_a_query_over_the_limit_is_an_error_and_the_next_one_works(self):
		from retail_tower_erpnext_connector.connector.supplier_balance import frappe_glue

		source = frappe_glue.FrappeBalanceSource()
		source.currency()
		slow = mock.patch.object(frappe_glue, "_LIVE_ENTRIES", ("select sleep(3)",))
		with slow, mock.patch.object(frappe_glue, "_BOOKS_LIMIT_S", 0.2):
			with self.assertRaises(frappe.db.OperationalError) as caught:
				source.books()
		self.assertEqual(caught.exception.args[0], 1969)
		with mock.patch.object(frappe_glue, "_BOOKS_LIMIT_S", 0), self.assertRaises(TimeoutError):
			source.books()
		self.assertFalse(source.books().has_history)
