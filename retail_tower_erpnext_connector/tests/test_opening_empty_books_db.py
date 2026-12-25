# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-92 bench evidence: the empty-books check of an opening (``requireEmptyBooks``), on a REAL ERPNext v16 site.

Whose live entries stop an opening of a business with a books start date, in every part and by name; that our own
opening documents never do, cancelled ones under the immutable ledger included; and that a check that fails or runs
too long is "try later". The other documents are ones ERPNext itself submits, except the POS Invoice row.

Isolation as in ``test_opening_db``. Runs only on a bench; without a connected site it skips.
"""

from unittest import mock

from retail_tower_erpnext_connector.tests.test_opening_db import (
	BATCH,
	ITEM,
	PART,
	SOURCE,
	OpeningBenchCase,
	frappe,
)


class TestEmptyBooksOnBench(OpeningBenchCase):
	def setUp(self):
		super().setUp()
		if self._foreign() is not None:
			self.skipTest("the site's Company already has books")

	def _wire(self, kind, external_id, body, payload, ref):
		return super()._wire(kind, external_id, body, {**payload, "requireEmptyBooks": True}, ref)

	def _foreign(self):
		from retail_tower_erpnext_connector.connector.posting.frappe_opening_port import FrappeOpeningPort

		return FrappeOpeningPort().foreign_entry(self.company, SOURCE)

	def _refused_for(self, item, doctype, name):
		outcome, ack = self._post(item)
		self.assertEqual(outcome, "permanently_rejected", ack)
		self.assertTrue(ack["reason"]["message"].startswith(f"books_not_empty: {doctype} {name} "), ack)

	def _posts(self, item):
		outcome, ack = self._post(item)
		self.assertEqual(outcome, "posted", ack)
		return frappe.get_doc(ack["documentRef"]["doctype"], ack["documentRef"]["name"])

	def _journal(self, debit, credit, company=None, **fields):
		company = company or self.company
		center = frappe.db.get_value("Company", company, "cost_center")
		doc = frappe.get_doc(
			{
				"doctype": "Journal Entry",
				"company": company,
				"posting_date": self.today,
				"accounts": [
					{"account": debit, "debit_in_account_currency": 70, "cost_center": center},
					{"account": credit, "credit_in_account_currency": 70, "cost_center": center},
				],
				**fields,
			}
		)
		doc.insert(ignore_permissions=True)
		doc.submit()
		return doc

	def _receipt(self, **line):
		doc = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"stock_entry_type": "Material Receipt",
				"company": self.company,
				"items": [{"item_code": f"{ITEM}-F", "qty": 5, "t_warehouse": self.warehouse, **line}],
			}
		)
		if not frappe.db.exists("Item", f"{ITEM}-F"):
			item = frappe.copy_doc(frappe.get_doc("Item", ITEM))
			item.item_code = item.item_name = f"{ITEM}-F"
			item.insert(ignore_permissions=True, set_name=f"{ITEM}-F")
		doc.insert(ignore_permissions=True)
		doc.submit()
		return doc

	# ------------------------------------------------------------------ whose entries count

	def test_one_foreign_document_stops_every_part_and_all_post_once_it_is_cancelled(self):
		doc = self._journal(self.cash, self.equity)
		self._refused_for(self._stock_item(), "Journal Entry", doc.name)
		self.assertEqual(self._post(self._ledger_item())[0], "failed_transient")  # it waits for the stock
		self.assertEqual(self._count("Stock Reconciliation", f"opening_stock:{PART}"), 0)
		doc.cancel()
		self._posts(self._stock_item())
		# A document posted between the parts, on Temporary Opening itself: named, not a wrong total.
		late = self._journal(self.temporary, self.equity)
		self._refused_for(self._ledger_item(), "Journal Entry", late.name)
		self.assertEqual(frappe.db.count("Customer", {"rt_customer_ref": ["is", "set"]}), 0)
		late.cancel()
		self._posts(self._ledger_item())
		self.assertEqual(self._temporary_balance(), 0)
		self.assertIsNone(self._foreign())

	def test_goods_at_zero_cost_stop_the_opening_though_they_write_no_ledger_entry(self):
		doc = self._receipt(allow_zero_valuation_rate=1)
		self.assertEqual(frappe.db.count("GL Entry", {"company": self.company, "is_cancelled": 0}), 0)
		self._refused_for(self._stock_item(), "Stock Entry", doc.name)

	def test_an_open_pos_invoice_stops_the_opening(self):
		row = {"doctype": "POS Invoice", "name": "RTV92-POS", "company": self.company, "docstatus": 1}
		frappe.get_doc(row).db_insert()
		self._refused_for(self._stock_item(), "POS Invoice", "RTV92-POS")
		frappe.db.set_value("POS Invoice", "RTV92-POS", "consolidated_invoice", "SINV-RTV92")
		self._posts(self._stock_item())

	def test_another_company_and_a_draft_do_not_count(self):
		other = "RTV92 Other Shop"
		company = {"doctype": "Company", "company_name": other, "abbr": "R92O", "country": "Egypt"}
		frappe.get_doc({**company, "default_currency": self.currency}).insert(ignore_permissions=True)
		of_other = {"company": other, "is_group": 0}
		cash = frappe.db.get_value("Account", {**of_other, "account_type": "Cash"})
		temporary = frappe.db.get_value("Account", {**of_other, "account_type": "Temporary"})
		self._journal(cash, temporary, company=other)
		draft = frappe.copy_doc(self._journal(cash, temporary, company=other))
		draft.insert(ignore_permissions=True)
		self.assertIsNone(self._foreign())

	def test_only_an_opening_reference_of_our_source_is_ours(self):
		for n, (source, external_id, ours) in enumerate(
			(
				(SOURCE, "opening_ledger:x#journal", True),
				(SOURCE, "opening_stock:x", True),
				(SOURCE, "openingXstock:x", False),
				(SOURCE, "sale:x", False),
				("another-system", "opening_ledger:y#journal", False),
			)
		):
			with self.subTest(source=source, external_id=external_id):
				frappe.db.savepoint(f"ref{n}")
				doc = self._journal(self.cash, self.equity)
				frappe.db.set_value(
					"Journal Entry", doc.name, {"rt_source_system": source, "rt_external_id": external_id}
				)
				self.assertEqual(self._foreign(), None if ours else f"Journal Entry {doc.name}")
				frappe.db.rollback(save_point=f"ref{n}")

	# ------------------------------------------------------------------ our own documents

	def test_our_cancelled_opening_does_not_stop_its_correction_even_with_the_immutable_ledger(self):
		frappe.db.set_single_value("Accounts Settings", "enable_immutable_ledger", 1)
		frappe.clear_cache()
		self._posts(self._stock_item()).cancel()
		live = {"company": self.company, "is_cancelled": 0}
		self.assertGreater(frappe.db.count("GL Entry", live), 0)
		self.assertIsNone(self._foreign())

	def test_a_lost_answer_is_told_again_though_the_books_have_moved_on(self):
		stock, journal = self._posts(self._stock_item()), self._posts(self._ledger_item())
		self._journal(self.cash, self.equity)
		self.assertIsNotNone(self._foreign())
		self.assertEqual(self._posts(self._stock_item()).name, stock.name)
		self.assertEqual(self._posts(self._ledger_item()).name, journal.name)
		self.assertEqual(self._count("Journal Entry", f"opening_ledger:{BATCH}#journal"), 1)

	# ------------------------------------------------------------------ never a guess

	def test_the_check_starts_a_new_snapshot(self):
		"""Without the commit, an entry a person posted since this run's first read would not be seen."""
		from retail_tower_erpnext_connector.connector.posting import frappe_opening_port as port

		steps = mock.Mock()
		steps.read.return_value = []
		with (
			mock.patch.object(frappe.db, "commit", steps.commit),
			mock.patch.object(port, "limited_sql", steps.read),
		):
			self._foreign()
		self.assertEqual([call[0] for call in steps.mock_calls], ["commit", "read", "read", "read"])

	def test_a_check_that_runs_too_long_or_fails_is_try_later(self):
		from retail_tower_erpnext_connector.connector.posting import frappe_opening_port as port

		for queries in (("select sleep(3), 1",), ("select a, b from `tabRTV92 Nothing`",)):
			with (
				self.subTest(queries=queries),
				mock.patch.object(port, "_FOREIGN_ENTRIES", queries),
				mock.patch.object(port, "_BOOKS_CHECK_LIMIT_S", 0.2),
			):
				with mock.patch.object(frappe, "logger") as logger:
					outcome, ack = self._post(self._stock_item())
				self.assertEqual(outcome, "failed_transient", ack)
				(record,) = logger.return_value.error.call_args.args
				self.assertEqual(record["event"], "posting.opening.books_check_failed")
		self.assertEqual(self._count("Stock Reconciliation", f"opening_stock:{PART}"), 0)
		self._posts(self._stock_item())
