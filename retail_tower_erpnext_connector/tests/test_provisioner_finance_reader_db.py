# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1660 (W10 I-3) — the read-only finance report identity on a real ERPNext v16 site (bench lane).

The frappe-free tests in ``tests/provisioner/test_finance_reader.py`` prove the plan/diff. This module
applies ``site_ops.ensure_finance_reader`` on the bench site and proves the RT-1660 acceptance:

* the step is idempotent: a second run applies nothing;
* the service user runs all nine wave reports through ``frappe.desk.query_report.run``;
* it holds no create, write, submit, cancel or delete right on the accounting doctypes, and an insert
  as that user is a permission refusal;
* a user without the role is refused every report;
* the Company User Permission limits it to the site's Company. The data-level two-Company proof (a
  second Company's rows absent from the reports) is RT-1449 Step 0 V5 and the W10 V-1 lab run: a
  second Company cannot be created and rolled back inside this test's transaction.

Isolation: everything runs inside the test transaction with ``frappe.flags.rt_provisioner_no_commit``
and is rolled back in cleanup, then the cache is cleared, so no role, permission, user or Custom Role
survives. The setup wizard is the same not-undoable exception as in
``test_provisioner_site_ops_db.py``. Runs only on a bench (``bench run-tests``); otherwise it skips.
"""

import unittest

try:
	import frappe
except ImportError:  # the frappe-free unit-test environment
	frappe = None

from retail_tower_erpnext_connector.provisioner import finance_reader as fr

from .test_provisioner_site_ops_db import WIZARD_ARGS

NO_COMMIT = "rt_provisioner_no_commit"
UNRELATED_ROLE = "RT1660 Unrelated Role"
NO_ROLE_USER = "rt1660-norole@retail-tower.invalid"
WRITE_DOCTYPES = (
	"Journal Entry",
	"Payment Entry",
	"Sales Invoice",
	"Purchase Invoice",
	"GL Entry",
	"Account",
	"Cost Center",
	"Period Closing Voucher",
)
WRITE_RIGHTS = ("create", "write", "submit", "cancel", "delete")


def _connected_site() -> bool:
	return frappe is not None and bool(getattr(getattr(frappe, "local", None), "site", None))


class TestProvisionerFinanceReader(unittest.TestCase):
	def setUp(self):
		if not _connected_site():
			self.skipTest("needs a bench site with the app installed (bench run-tests)")
		from retail_tower_erpnext_connector.provisioner import site_ops

		self.ops = site_ops
		if not self.ops.inspect()["setup_complete"]:
			self.ops.setup_wizard(WIZARD_ARGS)  # not undoable: only on a site that is not set up yet
		companies = frappe.get_all("Company", pluck="name")
		if len(companies) != 1:
			self.skipTest("the site does not have exactly one Company")
		self.company = companies[0]
		frappe.flags[NO_COMMIT] = True
		self.addCleanup(self._rollback)
		self.result = self.ops.ensure_finance_reader({"company": self.company})

	def _rollback(self):
		frappe.set_user("Administrator")
		frappe.flags.pop(NO_COMMIT, None)
		frappe.db.rollback()
		frappe.clear_cache()

	# --- the identity ------------------------------------------------------------------------------

	def test_the_first_run_applies_and_a_second_run_applies_nothing(self):
		self.assertEqual(self.result["version"], fr.VERSION)
		self.assertTrue(self.result["applied"])
		again = self.ops.ensure_finance_reader({"company": self.company})
		self.assertEqual(again["applied"], [])
		self.assertEqual(self.ops.inspect()["finance_reader_pending"], [])

	def test_the_role_rows_grant_exactly_the_planned_rights_and_keep_the_standard_rows(self):
		for doctype in (*fr.READ_REPORT_DOCTYPES, *fr.READ_ONLY_DOCTYPES):
			row = frappe.db.get_value(
				"Custom DocPerm",
				{"parent": doctype, "role": fr.ROLE, "permlevel": 0},
				list(fr.RIGHTS),
				as_dict=True,
			)
			self.assertEqual({r: int(row[r] or 0) for r in fr.RIGHTS}, fr.wanted_rights(doctype), doctype)
			others = frappe.db.count("Custom DocPerm", {"parent": doctype, "role": ["!=", fr.ROLE]})
			self.assertGreater(others, 0, f"standard rows of {doctype} were not copied first")

	def test_each_report_keeps_its_stock_roles_and_gains_the_role(self):
		for report in fr.REPORTS:
			name = frappe.db.get_value("Custom Role", {"report": report})
			roles = set(
				frappe.get_all(
					"Has Role", filters={"parent": name, "parenttype": "Custom Role"}, pluck="role"
				)
			)
			stock = set(
				frappe.get_all("Has Role", filters={"parent": report, "parenttype": "Report"}, pluck="role")
			)
			self.assertIn(fr.ROLE, roles, report)
			self.assertTrue(stock <= roles, report)

	def test_the_service_user_has_only_the_role_and_only_this_company(self):
		from frappe.permissions import get_user_permissions, has_user_permission

		roles = set(frappe.get_roles(fr.SERVICE_USER)) - {"All", "Guest", "Desk User"}
		self.assertEqual(roles, {fr.ROLE})
		perms = get_user_permissions(fr.SERVICE_USER).get("Company", [])
		self.assertEqual([p.get("doc") for p in perms], [self.company])
		# unsaved Documents: has_user_permission reads doc.meta, which a plain frappe._dict lacks
		own = frappe.get_doc({"doctype": "Account", "account_name": "RT1660 own", "company": self.company})
		other = frappe.get_doc(
			{"doctype": "Account", "account_name": "RT1660 other", "company": "RT1660 Other Co"}
		)
		self.assertTrue(has_user_permission(own, user=fr.SERVICE_USER))
		self.assertFalse(has_user_permission(other, user=fr.SERVICE_USER))

	# --- running the reports -----------------------------------------------------------------------

	def _filters(self, report):
		from erpnext.accounts.utils import get_fiscal_year
		from frappe.utils import getdate, nowdate

		today = nowdate()
		fy, start, _end = get_fiscal_year(today, company=self.company)
		start, end = str(getdate(start)), str(getdate(today))
		if report == "Trial Balance":
			return {"company": self.company, "fiscal_year": fy, "from_date": start, "to_date": end}
		if report in ("Profit and Loss Statement", "Balance Sheet", "Cash Flow"):
			return {
				"company": self.company,
				"filter_based_on": "Date Range",
				"period_start_date": start,
				"period_end_date": end,
				"periodicity": "Monthly",
				"selected_view": "Report",
			}
		if report == "General Ledger":
			return {
				"company": self.company,
				"from_date": start,
				"to_date": end,
				"categorize_by": "Categorize by Voucher (Consolidated)",
			}
		if report in ("Accounts Receivable", "Accounts Payable"):
			return {
				"company": self.company,
				"report_date": end,
				"ageing_based_on": "Due Date",
				"range": "30, 60, 90, 120",
			}
		if report == "Stock Balance":
			return {"company": self.company, "from_date": start, "to_date": end}
		return {"company": self.company, "account": self._bank_account(), "report_date": end}

	def _bank_account(self):
		name = frappe.db.get_value(
			"Account", {"company": self.company, "account_type": "Bank", "is_group": 0}, "name"
		)
		if name:
			return name
		parent = frappe.db.get_value(
			"Account", {"company": self.company, "account_type": "Bank", "is_group": 1}, "name"
		) or frappe.db.get_value(
			"Account", {"company": self.company, "root_type": "Asset", "is_group": 1}, "name"
		)
		doc = frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": "RT1660 Bank",
				"parent_account": parent,
				"company": self.company,
				"account_type": "Bank",
				"is_group": 0,
			}
		)
		doc.insert(ignore_permissions=True)
		return doc.name

	def _run_as(self, user, report):
		from frappe.desk.query_report import run

		filters = self._filters(report)  # built as Administrator (the bank account may be created)
		frappe.set_user(user)
		try:
			return run(report, filters=filters, ignore_prepared_report=True)
		finally:
			frappe.set_user("Administrator")

	def test_the_service_user_runs_every_wave_report(self):
		failures = {}
		for report in fr.REPORTS:
			try:
				result = self._run_as(fr.SERVICE_USER, report)
				self.assertIn("result", result, report)
			except Exception as exc:
				failures[report] = f"{type(exc).__name__}: {exc}"
		self.assertEqual(failures, {})

	def test_a_user_without_the_role_is_refused_every_report(self):
		if not frappe.db.exists("Role", UNRELATED_ROLE):
			frappe.get_doc({"doctype": "Role", "role_name": UNRELATED_ROLE, "desk_access": 1}).insert(
				ignore_permissions=True
			)
		frappe.get_doc(
			{
				"doctype": "User",
				"email": NO_ROLE_USER,
				"first_name": "RT1660 No Role",
				"send_welcome_email": 0,
				"user_type": "System User",
				"roles": [{"role": UNRELATED_ROLE}],
			}
		).insert(ignore_permissions=True)
		allowed = []
		for report in fr.REPORTS:
			try:
				self._run_as(NO_ROLE_USER, report)
				allowed.append(report)
			except frappe.PermissionError:
				pass
		self.assertEqual(allowed, [])

	# --- no write path -----------------------------------------------------------------------------

	def test_the_service_user_cannot_create_submit_or_cancel_accounting_documents(self):
		granted = {
			(doctype, right)
			for doctype in WRITE_DOCTYPES
			for right in WRITE_RIGHTS
			if frappe.has_permission(doctype, right, user=fr.SERVICE_USER)
		}
		self.assertEqual(granted, set())
		frappe.set_user(fr.SERVICE_USER)
		try:
			for doctype in ("Journal Entry", "Account", "Cost Center"):
				with self.assertRaises(frappe.PermissionError, msg=doctype):
					frappe.get_doc({"doctype": doctype, "company": self.company}).insert()
		finally:
			frappe.set_user("Administrator")
