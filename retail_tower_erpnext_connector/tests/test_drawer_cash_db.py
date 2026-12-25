# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-111 bench evidence: drawer cash on a REAL ERPNext v16 site, one submitted Journal Entry per fact.

The unit tests (``tests/posting/test_drawer_cash_flow.py``) prove every branch against a fake port. This module runs
the leg with the real :class:`FrappeDrawerCashPort`, so ERPNext itself checks and writes the document and the GL:

* every reason in both directions, and a count that is over or short, move Cash and the mapped account;
* for a whole shift, Cash moves by exactly the counted cash less the opening float;
* a repeat posts nothing, and an account changed since does not disturb it;
* an account that does not fit is refused with nothing left behind, on the form and at posting;
* a closed period, a frozen date and a missing fiscal year are refused as ``closed_period``;
* the entry is written by the ``RT Drawer Cash Writer`` user, whose role can do that and no more.

Isolation as in ``test_opening_db``: the test transaction with ``frappe.db.commit`` patched to a no-op, rolled back in
cleanup. Runs only on a bench (``bench --site <site> run-tests``); without a connected site it skips.
"""

import unittest
import uuid
from decimal import Decimal
from unittest import mock

try:
	import frappe
except ImportError:  # the frappe-free unit-test environment
	frappe = None

SOURCE = "retail-tower"
MODE = "RTV111 Cash"
YEAR = 2026
PORT = "retail_tower_erpnext_connector.connector.posting.frappe_drawer_cash_port.FrappeDrawerCashPort"
DAY = f"{YEAR}-06-15"


def _connected_site() -> bool:
	return frappe is not None and bool(getattr(getattr(frappe, "local", None), "site", None))


class _Client:
	def __init__(self):
		self.acks = []

	def ack_outcome(self, ref, request, idempotency_key=None):
		self.acks.append(request.to_wire())


class _Store:
	def get_document_ref(self, key):
		return None

	def record_posted(self, key, ref):
		pass


class TestDrawerCashOnBench(unittest.TestCase):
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
		self.addCleanup(frappe.clear_cache)  # after the rollback: roles, users and fiscal years are cached
		self.addCleanup(frappe.db.rollback)
		patcher = mock.patch.object(frappe.db, "commit", lambda *args, **kwargs: None)
		patcher.start()
		self.addCleanup(patcher.stop)
		frappe.db.set_single_value("Global Defaults", "default_company", self.company)
		ensure_fiscal_year(YEAR)
		self.currency = frappe.db.get_value("Company", self.company, "default_currency")
		self.cash = self._account("Drawer", "Asset", account_type="Cash")
		self.safe = self._account("Safe", "Asset")
		self.petty = self._account("Petty", "Expense")
		self.other = self._account("Other", "Liability")
		self.over_short = self._account("Over Short", "Expense")
		frappe.get_doc(
			{
				"doctype": "Mode of Payment",
				"mode_of_payment": MODE,
				"type": "Cash",
				"accounts": [{"company": self.company, "default_account": self.cash}],
			}
		).insert(ignore_permissions=True)
		self._map(
			safe_deposits=self.safe,
			petty_expense=self.petty,
			other=self.other,
			over_short=self.over_short,
		)
		site_ops.ensure_drawer_cash_writer({"company": self.company})
		self.assertEqual(site_ops.inspect()["drawer_cash_writer_pending"], [])

	def _account(self, name, root_type, company=None, **extra):
		company = company or self.company
		parent = frappe.get_all(
			"Account",
			filters={
				"company": company,
				"root_type": root_type,
				"is_group": 1,
				"parent_account": ["is", "set"],
			},
			pluck="name",
			order_by="lft asc",
			limit=1,
		)[0]
		doc = frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": f"RTV111 {name}",
				"company": company,
				"parent_account": parent,
				**extra,
			}
		)
		return doc.insert(ignore_permissions=True).name

	def _settings(self, accounts):
		doc = frappe.get_single("Connector Settings")
		doc.set("drawer_cash_accounts", [{"reason": k, "account": v} for k, v in accounts.items()])
		doc.set("tender_mode_map", [{"tender_method": "cash", "mode_of_payment": MODE}])
		return doc

	def _map(self, **accounts):
		"""Save the map through the form's own checks."""
		self._settings(accounts).save(ignore_permissions=True)

	def _force_map(self, reason, account):
		"""Point a saved row at an account behind the form's back, as when the account changed after the save."""
		frappe.db.set_value(
			"RT Drawer Cash Account Row",
			{"parent": "Connector Settings", "reason": reason},
			"account",
			account,
		)

	def _wire(self, *, reason=None, direction="out", amount="50.00", day=DAY, ref=None):
		ref = ref or str(uuid.uuid4())
		fact = "movement" if reason else "variance"
		body = {
			"fact": fact,
			"shiftRef": str(uuid.uuid4()) if reason else ref,
			"storeId": str(uuid.uuid4()),
			"direction": direction,
			"amount": amount,
			"currencyCode": self.currency,
			"occurredAt": f"{day}T10:00:00.000Z",
		}
		if reason:
			body |= {"movementRef": ref, "reasonCode": reason}
		return {
			"workItemRef": str(uuid.uuid4()),
			"kind": "drawer_cash",
			"sourceSystem": SOURCE,
			"externalId": f"drawer_cash:{fact}:{ref}",
			"payloadHash": "d" * 64,
			"businessDate": day,
			"itemCursor": "c-1",
			"drawerCash": body,
		}

	def _post(self, wire):
		from retail_tower_erpnext_connector.connector.posting import contracts as c
		from retail_tower_erpnext_connector.connector.posting.drawer_cash_flow import (
			post_drawer_cash_work_item,
		)
		from retail_tower_erpnext_connector.connector.posting.frappe_drawer_cash_port import (
			FrappeDrawerCashPort,
		)

		client, user = _Client(), frappe.session.user
		outcome = post_drawer_cash_work_item(
			c.PostingWorkItem.from_wire(wire),
			client=client,
			store=_Store(),
			port=FrappeDrawerCashPort(MODE),
		)
		self.assertEqual(frappe.session.user, user)  # the write identity never leaks past the post
		return outcome, client.acks[-1]

	def _balance(self, account):
		rows = frappe.get_all(
			"GL Entry", filters={"account": account, "is_cancelled": 0}, fields=["debit", "credit"]
		)
		return sum((Decimal(str(r.debit)) - Decimal(str(r.credit)) for r in rows), Decimal(0))

	def _entries(self, wire):
		return frappe.get_all(
			"Journal Entry",
			filters={"rt_source_system": SOURCE, "rt_external_id": wire["externalId"]},
			pluck="name",
		)

	def _refused(self, wire, category, text):
		outcome, ack = self._post(wire)
		self.assertEqual((outcome, ack["reason"]["category"]), ("permanently_rejected", category), ack)
		self.assertIn(text, ack["reason"]["message"])
		self.assertEqual(self._entries(wire), [])  # not even a draft
		return ack

	def test_every_fact_moves_cash_and_its_account_both_ways(self):
		cases = [
			("bank_drop", self.safe),
			("float_top_up", self.safe),
			("petty_expense", self.petty),
			("other", self.other),
			(None, self.over_short),
		]
		for reason, account in cases:
			for direction, sign in (("out", -1), ("in", 1)):
				with self.subTest(reason=reason, direction=direction):
					cash, side = self._balance(self.cash), self._balance(account)
					outcome, ack = self._post(self._wire(reason=reason, direction=direction, amount="12.35"))
					self.assertEqual(outcome, "posted", ack)
					self.assertEqual(self._balance(self.cash) - cash, sign * Decimal("12.35"))
					self.assertEqual(self._balance(account) - side, -sign * Decimal("12.35"))
					doc = frappe.get_doc("Journal Entry", ack["documentRef"]["name"])
					self.assertEqual((doc.docstatus, doc.voucher_type), (1, "Cash Entry"))
					self.assertEqual(str(doc.posting_date), DAY)
					self.assertEqual(doc.owner, "rt-drawer-cash-writer@retail-tower.invalid")
					self.assertTrue(all(row.cost_center for row in doc.accounts))

	def test_the_entry_and_the_ledger_show_the_till_time_and_a_corrected_date(self):
		wire = self._wire(reason="petty_expense")
		wire["drawerCash"] |= {"occurredAt": "2020-01-01T08:00:00.000Z", "dateCorrected": True}
		outcome, ack = self._post(wire)
		self.assertEqual(outcome, "posted", ack)
		name = ack["documentRef"]["name"]
		ledger = frappe.get_all("GL Entry", filters={"voucher_no": name}, pluck="remarks")
		self.assertEqual(len(ledger), 2)
		for text in (frappe.db.get_value("Journal Entry", name, "remark"), *ledger):
			self.assertIn("Till time 2020-01-01T08:00:00.000Z", text)
			self.assertIn(f"dated {DAY}", text)
			self.assertIn(wire["drawerCash"]["movementRef"], text)
		self.assertFalse(frappe.get_meta("Journal Entry").get_field("remark").hidden)

	def test_a_whole_shift_moves_cash_by_the_count_less_the_float(self):
		"""Float 200; sales 100 and 100; refund 30; 40 to the safe; 15 put in: expected 345, counted 338.25."""
		self._sale("100")
		self._sale("100", refund="30")
		for wire in (
			self._wire(reason="bank_drop", direction="out", amount="40"),
			self._wire(reason="other", direction="in", amount="15"),
			self._wire(direction="out", amount="6.75"),
		):
			outcome, ack = self._post(wire)
			self.assertEqual(outcome, "posted", ack)
		self.assertEqual(self._balance(self.cash), Decimal("338.25") - Decimal("200"))

	def _sale(self, amount, refund=None):
		"""A cash sale as ERPNext's own POS invoice, and optionally cash back on it."""
		from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_sales_return

		if not frappe.db.exists("Customer", "RTV111 Walk-in"):
			frappe.get_doc(
				{
					"doctype": "Customer",
					"customer_name": "RTV111 Walk-in",
					"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}),
					"territory": frappe.db.get_value("Territory", {"is_group": 0}),
				}
			).insert(ignore_permissions=True, set_name="RTV111 Walk-in")
			frappe.get_doc(
				{
					"doctype": "Item",
					"item_code": "RTV111-SVC",
					"item_group": frappe.db.get_value("Item Group", {"is_group": 0}),
					"stock_uom": "Nos",
					"is_stock_item": 0,
				}
			).insert(ignore_permissions=True, set_name="RTV111-SVC")
		doc = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"company": self.company,
				"customer": "RTV111 Walk-in",
				"set_posting_time": 1,
				"posting_date": DAY,
				"due_date": DAY,
				"is_pos": 1,
				"items": [{"item_code": "RTV111-SVC", "qty": 1, "rate": amount}],
				"payments": [{"mode_of_payment": MODE, "amount": amount, "account": self.cash}],
			}
		)
		doc.insert(ignore_permissions=True)
		doc.submit()
		if refund:
			back = make_sales_return(doc.name)
			back.update({"set_posting_time": 1, "posting_date": DAY, "due_date": DAY})
			back.items[0].rate = refund
			back.set("payments", [{"mode_of_payment": MODE, "amount": f"-{refund}", "account": self.cash}])
			back.insert(ignore_permissions=True)
			back.submit()

	def test_a_repeat_posts_nothing_also_after_the_account_changed(self):
		wire = self._wire(reason="petty_expense")
		_, first = self._post(wire)
		cash = self._balance(self.cash)
		self._map(petty_expense=self.over_short)
		outcome, again = self._post(wire)
		self.assertEqual((outcome, again["documentRef"]), ("posted", first["documentRef"]))
		self.assertEqual((len(self._entries(wire)), self._balance(self.cash)), (1, cash))
		wire["drawerCash"]["amount"] = "51.00"
		self.assertEqual(self._post(wire)[0], "reconciliation_required")
		frappe.get_doc("Journal Entry", first["documentRef"]["name"]).cancel()
		self.assertEqual(self._post(wire)[0], "reconciliation_required")
		self.assertEqual(len(self._entries(wire)), 1)

	def test_the_unique_index_refuses_a_second_entry_for_the_same_key(self):
		from retail_tower_erpnext_connector.connector.posting import drawer_cash_flow as f
		from retail_tower_erpnext_connector.connector.posting.frappe_drawer_cash_port import (
			FrappeDrawerCashPort,
		)

		wire = self._wire(reason="other")
		self._post(wire)
		payload = frappe.get_doc("Journal Entry", self._entries(wire)[0]).as_dict()
		copy = {
			k: payload[k]
			for k in (
				"doctype",
				"voucher_type",
				"company",
				"posting_date",
				"rt_source_system",
				"rt_external_id",
			)
		}
		copy["accounts"] = [
			{
				k: r[k]
				for k in (
					"account",
					"cost_center",
					"debit_in_account_currency",
					"credit_in_account_currency",
				)
			}
			for r in payload["accounts"]
		]
		with self.assertRaises(f.DrawerCashDuplicateProvenance):
			FrappeDrawerCashPort(MODE).submit(copy)
		self.assertEqual(len(self._entries(wire)), 1)

	def test_an_account_that_does_not_fit_is_refused_by_the_form_and_at_posting(self):
		other_company = frappe.get_doc(
			{
				"doctype": "Company",
				"company_name": "RTV111 Second Co",
				"abbr": "RTV2",
				"default_currency": self.currency,
				"country": "Egypt",
			}
		).insert(ignore_permissions=True)
		group = frappe.get_all(
			"Account",
			filters={"company": self.company, "root_type": "Expense", "is_group": 1},
			pluck="name",
			limit=1,
		)[0]
		foreign = "USD" if self.currency != "USD" else "EUR"
		cases = {
			"group": group,
			"disabled": self._account("Disabled", "Expense", disabled=1),
			f"in {foreign}": self._account("Foreign", "Asset", account_currency=foreign),
			"does not exist": self._account("Elsewhere", "Expense", company=other_company.name),
			"Bank": self._account("Bank", "Asset", account_type="Bank"),
			"Receivable": self._account("Receivable", "Asset", account_type="Receivable"),
			"Tax": self._account("Tax", "Liability", account_type="Tax"),
			"Stock": self._account("Stock", "Asset", account_type="Stock"),
			"Temporary Opening": self._account("Temporary", "Asset", account_type="Temporary"),
			"Cash account itself": self.cash,
		}
		for text, account in cases.items():
			with self.subTest(text):
				with self.assertRaises(frappe.ValidationError) as caught:
					self._map(other=account)
				self.assertIn(text, str(caught.exception))
		self._map(other=self.other)
		for text, account in cases.items():
			with self.subTest(text, at="posting"):
				self._force_map("other", account)
				self._refused(self._wire(reason="other"), "unmapped_account", text)
		self._refused(self._wire(reason="petty_expense"), "unmapped_account", "petty_expense")

	def test_the_form_saves_other_things_while_a_saved_account_went_bad(self):
		frappe.db.set_value("Account", self.petty, "disabled", 1)
		doc = frappe.get_single("Connector Settings")
		doc.save(ignore_permissions=True)
		self.assertEqual(len(doc.drawer_cash_accounts), 4)
		self._refused(self._wire(reason="petty_expense"), "unmapped_account", "disabled")

	def test_dates_the_books_do_not_accept_are_refused_as_a_closed_period(self):
		self._refused(self._wire(reason="other", day="1999-01-01"), "closed_period", "1999")
		frappe.get_doc(
			{
				"doctype": "Accounting Period",
				"period_name": "RTV111 March",
				"company": self.company,
				"start_date": f"{YEAR}-03-01",
				"end_date": f"{YEAR}-03-31",
				"closed_documents": [{"document_type": "Journal Entry", "closed": 1}],
			}
		).insert(ignore_permissions=True)
		self._refused(self._wire(reason="other", day=f"{YEAR}-03-10"), "closed_period", "")
		frappe.db.set_value("Company", self.company, "accounts_frozen_till_date", f"{YEAR}-05-31")
		frappe.clear_document_cache("Company", self.company)
		self._refused(self._wire(reason="other", day=f"{YEAR}-05-10"), "closed_period", "")
		self.assertEqual(self._post(self._wire(reason="other"))[0], "posted")

	def test_a_cost_centre_that_can_take_no_entry_is_refused_by_the_form(self):
		group = frappe.db.get_value("Cost Center", {"company": self.company, "is_group": 1})
		doc = self._settings({"petty_expense": self.petty})
		doc.drawer_cash_accounts[0].cost_center = group
		with self.assertRaises(frappe.ValidationError) as caught:
			doc.save(ignore_permissions=True)
		self.assertIn("cost centre", str(caught.exception))

	def test_a_failure_that_decides_nothing_about_the_fact_is_offered_again(self):
		"""A killed query, or a right the site lost, must never refuse a fact for good."""
		from erpnext.accounts.doctype.journal_entry.journal_entry import JournalEntry
		from erpnext.utilities.naming import NamingSeriesNotSetError
		from pymysql.err import DataError

		lost = [frappe.db.OperationalError(code, "x") for code in (1290, 1317, 1969)]
		errors = [
			*lost,
			DataError(1406, "x"),
			frappe.PermissionError("x"),
			frappe.DocumentLockedError("x"),
			frappe.InReadOnlyMode("x"),
			ConnectionError("x"),
			frappe.QueueOverloaded("x"),
			frappe.RateLimitExceededError("x"),
			frappe.DoesNotExistError("x"),
			frappe.ImplicitCommitError("x"),
			NamingSeriesNotSetError("x"),
		]
		for error in errors:
			with self.subTest(error=repr(error)):
				wire = self._wire(reason="other")
				with mock.patch.object(JournalEntry, "on_submit", side_effect=error):
					self.assertEqual(self._post(wire)[0], "failed_transient")
				self.assertEqual(self._entries(wire), [])
				self.assertEqual(self._post(wire)[0], "posted")
		with mock.patch.object(JournalEntry, "on_submit", side_effect=frappe.ValidationError("no")):
			self._refused(self._wire(reason="other"), "validation", "erpnext_refused")

	def test_a_lost_connection_or_the_time_limit_ends_the_run_without_an_answer(self):
		from erpnext.accounts.doctype.journal_entry.journal_entry import JournalEntry

		from retail_tower_erpnext_connector.connector.job_time_limit import JobTimeLimit
		from retail_tower_erpnext_connector.connector.posting.drawer_cash_flow import DrawerCashUnanswered

		lost = [frappe.db.OperationalError(code, "x") for code in (1053, 1927, 2006, 2013)]
		wire = self._wire(reason="other")
		for error in (*lost, frappe.db.InterfaceError(0, ""), JobTimeLimit("x")):
			for target, name in ((JournalEntry, "on_submit"), (frappe, "get_all")):
				with self.subTest(error=repr(error), at=name):
					with (
						mock.patch.object(target, name, side_effect=error),
						mock.patch.object(_Client, "ack_outcome") as ack,
					):
						with self.assertRaises((DrawerCashUnanswered, JobTimeLimit)):
							self._post(wire)
					ack.assert_not_called()
					self.assertEqual(self._entries(wire), [])
		self.assertEqual(self._post(wire)[0], "posted")

	def test_a_company_whose_default_cost_centre_is_a_group(self):
		group = frappe.db.get_value("Cost Center", {"company": self.company, "is_group": 1})
		leaf = frappe.db.get_value("Company", self.company, "cost_center")
		frappe.db.set_value("Company", self.company, "cost_center", group)
		frappe.clear_document_cache("Company", self.company)
		with self.assertRaises(frappe.ValidationError):
			self._map(petty_expense=self.petty)
		doc = self._settings({"petty_expense": self.petty})
		doc.drawer_cash_accounts[0].cost_center = leaf
		doc.save(ignore_permissions=True)
		outcome, ack = self._post(self._wire(reason="petty_expense"))
		self.assertEqual(outcome, "posted", ack)

	def test_a_writer_without_its_right_posts_nothing(self):
		frappe.db.delete("Custom DocPerm", {"parent": "Journal Entry", "role": "RT Drawer Cash Writer"})
		frappe.clear_cache()
		wire = self._wire(reason="other")
		with mock.patch(f"{PORT}.submit") as submit:
			self.assertEqual(self._post(wire)[0], "failed_transient")
		submit.assert_not_called()

	def test_a_site_that_is_not_ready_never_refuses_a_fact(self):
		settings = "retail_tower_erpnext_connector.connector.drawer_cash_settings"
		for name, failure in (
			("map_rows", {"side_effect": frappe.DoesNotExistError("DocType")}),
			("read_company", {"return_value": None}),
		):
			with self.subTest(name), mock.patch(f"{settings}.{name}", **failure):
				self.assertEqual(self._post(self._wire(reason="other"))[0], "failed_transient")

	def test_an_entry_is_not_kept_when_what_follows_it_fails(self):
		"""The next item commits the same transaction, so "try later" may leave nothing in it."""
		from retail_tower_erpnext_connector.connector.posting.drawer_cash_flow import DrawerCashUnanswered

		wire = self._wire(reason="other")
		with mock.patch(f"{PORT}.ledger_effect", side_effect=RuntimeError("x")):
			self.assertEqual(self._post(wire)[0], "failed_transient")
		self.assertEqual((self._entries(wire), self._balance(self.cash)), ([], 0))
		with mock.patch.object(_Store, "record_posted", side_effect=RuntimeError("x")):
			with self.assertRaises(DrawerCashUnanswered):
				self._post(wire)
		self.assertEqual((self._entries(wire), self._balance(self.cash)), ([], 0))
		self.assertEqual(self._post(wire)[0], "posted")

	def test_a_split_cost_centre_never_moves_cash_by_another_amount(self):
		default = frappe.db.get_value("Company", self.company, "cost_center")
		parent = frappe.db.get_value("Cost Center", default, "parent_cost_center")
		parts = [
			frappe.get_doc(
				{
					"doctype": "Cost Center",
					"cost_center_name": f"RT Part {i}",
					"company": self.company,
					"parent_cost_center": parent,
				}
			).insert(ignore_permissions=True)
			for i in range(3)
		]
		split_from = f"{YEAR}-06-01"
		shares = zip(parts, (33.33, 33.33, 33.34), strict=True)
		frappe.get_doc(
			{
				"doctype": "Cost Center Allocation",
				"main_cost_center": default,
				"company": self.company,
				"valid_from": split_from,
				"allocation_percentages": [{"cost_center": p.name, "percentage": s} for p, s in shares],
			}
		).submit()
		# A split that is still to come refuses nothing yet, but the form already asks for another cost centre.
		self.assertEqual(self._post(self._wire(reason="other", day=f"{YEAR}-05-31"))[0], "posted")
		with self.assertRaises(frappe.ValidationError):
			self._map(petty_expense=self.petty)
		self._refused(self._wire(reason="other", day=split_from), "unmapped_account", "allocation")
		# Past that check too, the ledger decides: the entry is taken back.
		with mock.patch(
			"retail_tower_erpnext_connector.connector.drawer_cash_settings._takes_entries", return_value=True
		):
			self._refused(self._wire(reason="other", day=split_from), "validation", "ledger_mismatch")

	def test_a_disabled_cost_centre_is_refused_by_the_form_but_a_saved_row_still_posts(self):
		leaf = frappe.db.get_value("Company", self.company, "cost_center")
		doc = self._settings({"petty_expense": self.petty})
		doc.drawer_cash_accounts[0].cost_center = leaf
		doc.save(ignore_permissions=True)
		frappe.db.set_value("Cost Center", leaf, "disabled", 1)
		self.assertEqual(self._post(self._wire(reason="petty_expense"))[0], "posted")
		doc = self._settings({"petty_expense": self.petty, "other": self.other})
		doc.drawer_cash_accounts[0].cost_center = leaf
		with self.assertRaises(frappe.ValidationError) as caught:
			doc.save(ignore_permissions=True)
		self.assertIn("disabled", str(caught.exception))

	def test_an_amount_with_more_decimals_than_erpnext_keeps_is_refused(self):
		self._refused(self._wire(reason="other", amount="0.3355"), "validation", "invalid_amount")

	def test_the_writer_can_post_entries_and_nothing_else(self):
		from retail_tower_erpnext_connector.connector.drawer_cash_writer import SERVICE_USER

		can = lambda doctype, right: frappe.has_permission(doctype, right, user=SERVICE_USER)  # noqa: E731
		self.assertTrue(all(can("Journal Entry", r) for r in ("read", "create", "submit")))
		self.assertFalse(any(can("Journal Entry", r) for r in ("cancel", "delete", "amend")))
		for doctype in ("Sales Invoice", "Payment Entry", "Stock Entry", "Customer", "Connector Settings"):
			self.assertFalse(can(doctype, "read") or can(doctype, "create"), doctype)
		frappe.db.delete("Has Role", {"parent": SERVICE_USER})
		frappe.clear_cache(user=SERVICE_USER)
		wire = self._wire(reason="other")
		self.assertEqual(self._post(wire)[0], "failed_transient")  # no write identity, no entry
		self.assertEqual(self._entries(wire), [])
