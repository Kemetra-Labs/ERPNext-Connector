# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-90 bench evidence: what recovering a failed opening batch relies on, on a REAL ERPNext v16 site.

* the look (``FrappeBalanceSource.opening_documents``) lists every live opening document and draft, tells a draft that
  ERPNext still works on, and leaves out cancelled documents and other sources, with the normal and with the
  immutable ledger;
* goods sold by weight, whose exact and rounded values differ, end at zero; a site with another rounding method or
  fewer decimals refuses the part before anything posts;
* an income, expense or frozen account, a blocked party, a repeated bill number, a taken or repeated name, a day without a fiscal year and a closed period stop the ledger before its first
  document and its first party;
* a ledger that stopped halfway finishes when it is offered again.

Isolation as in ``test_opening_db``. Runs only on a bench; without a connected site it skips.
"""

from decimal import Decimal
from unittest import mock

from retail_tower_erpnext_connector.tests.test_opening_db import (
	BATCH,
	CUSTOMER_REF,
	ITEM,
	PART,
	SOURCE,
	SUPPLIER_REF,
	OpeningBenchCase,
	frappe,
)

OTHER_CUSTOMER_REF = "0d170300-0000-7000-8000-000000000013"
ROW = "0d170300-0000-7000-8000-0000000000c1"
OTHER_ROW = "0d170300-0000-7000-8000-0000000000c2"
PAYABLE = "0d170300-0000-7000-8000-0000000000c3"


class TestOpeningRecoveryOnBench(OpeningBenchCase):
	# ------------------------------------------------------------------ work items with changes

	def _changed(self, build, change):
		"""The work item ``build`` makes, with ``change`` applied to its body first."""
		wire = self._wire

		def changed(kind, external_id, body, payload, ref):
			change(payload)
			return wire(kind, external_id, body, payload, ref)

		with mock.patch.object(self, "_wire", changed):
			return build()

	def _stock(self, *lines):
		"""One line per ``(quantity, rate)``, each with its own Item."""

		def change(payload):
			(template,) = payload["lines"]
			payload["lines"] = []
			for n, (quantity, rate) in enumerate(lines):
				code = f"{ITEM}-W{n}"
				if not frappe.db.exists("Item", code):
					doc = frappe.copy_doc(frappe.get_doc("Item", ITEM))
					doc.item_code = doc.item_name = code
					doc.stock_uom = "Kg"
					doc.insert(ignore_permissions=True, set_name=code)
				payload["lines"].append(
					{
						**template,
						"lineRef": f"L{n}",
						"erpnextItemRef": {"doctype": "Item", "name": code},
						"quantity": quantity,
						"unit": "Kg",
						"valuationRate": rate,
					}
				)

		return self._changed(self._stock_item, change)

	def _ledger(self, change=lambda payload: None):
		"""The ledger of ``test_opening_db``, with references as Backend-Core sends them."""

		def with_refs(payload):
			payload["receivables"][0]["rowRef"] = ROW
			payload["payables"][0]["rowRef"] = PAYABLE
			change(payload)

		return self._changed(self._ledger_item, with_refs)

	def _post(self, item, store=None):
		from retail_tower_erpnext_connector.connector.posting import uom

		both = uom.UomMap({"Nos": "Nos", "Kg": "Kg"})
		with mock.patch.object(uom, "UomMap", lambda _units: both):
			return super()._post(item, store)

	def _refused(self, item, code):
		outcome, ack = self._post(item)
		self.assertEqual(outcome, "permanently_rejected", ack)
		self.assertTrue(ack["reason"]["message"].startswith(f"{code}:"), ack)

	def _look(self):
		from retail_tower_erpnext_connector.connector.supplier_balance.frappe_glue import FrappeBalanceSource

		return {
			d.external_id.split(":", 1)[0] + d.external_id.partition("#")[2].partition(":")[0]: (
				d.doctype,
				d.name,
				d.state,
			)
			for d in FrappeBalanceSource().opening_documents(SOURCE)
		}

	def _parties(self):
		return frappe.db.count("Customer", {"rt_customer_ref": ["is", "set"]}) + frappe.db.count(
			"Supplier", {"rt_supplier_ref": ["is", "set"]}
		)

	def _nothing_of_the_ledger(self, parties):
		self.assertEqual(set(self._look()), {"opening_stock"})
		self.assertEqual(self._parties(), parties)

	# ------------------------------------------------------------------ rounding

	def test_weighed_goods_whose_exact_and_rounded_values_differ_end_at_zero(self):
		# Exact: 0.67 + 1.25500 x 3.33 = 4.84915. Rounded per line: 0.34 + 0.34 + 4.18 = 4.86.
		self.assertEqual(
			self._post(self._stock(("0.335", "1"), ("0.335", "1"), ("1.255", "3.33")))[0], "posted"
		)
		self.assertEqual(self._temporary_balance(), Decimal("-4.86"))

		def owed(payload):
			payload["receivables"], payload["journalLines"] = [], []
			payload["payables"][0]["outstandingAmount"] = "4.86"

		outcome, ack = self._post(self._ledger(owed))
		self.assertEqual(outcome, "posted", ack)
		self.assertEqual(self._temporary_balance(), Decimal(0))

	def test_a_site_that_rounds_half_up_or_keeps_fewer_decimals_refuses_the_part(self):
		frappe.db.set_single_value("System Settings", "rounding_method", "Commercial Rounding")
		frappe.clear_cache()
		self._refused(self._stock(("0.345", "1")), "stock_value_rounding")
		self._refused(self._stock(("0.1234", "1")), "quantity_precision")
		self.assertEqual(self._look(), {})
		self.assertEqual(self._post(self._stock(("0.335", "1")))[0], "posted")  # both methods give 0.34

	# ------------------------------------------------------------------ before the first document

	def test_a_repeated_or_taken_name_stops_the_ledger_before_its_first_document(self):
		self.assertEqual(self._post(self._stock_item())[0], "posted")
		parties = self._parties()

		def two_of_one_name(payload):
			(row,) = payload["receivables"]
			half = {**row, "outstandingAmount": "150"}
			payload["receivables"] = [half, {**half, "rowRef": OTHER_ROW, "partyRef": OTHER_CUSTOMER_REF}]

		self._refused(self._ledger(two_of_one_name), "party_conflict")
		self._nothing_of_the_ledger(parties)

		def equal_for_the_database(payload):
			two_of_one_name(payload)
			payload["receivables"][0]["partyName"] = "Jose Perez RTV90"
			payload["receivables"][1]["partyName"] = "José Pérez RTV90"

		self._refused(self._ledger(equal_for_the_database), "party_conflict")
		self._nothing_of_the_ledger(parties)

		group = frappe.db.get_value("Supplier Group", {"is_group": 0}, "name")
		frappe.get_doc(
			{"doctype": "Supplier", "supplier_name": "RT1703 Bench Supplier", "supplier_group": group}
		).insert(ignore_permissions=True)
		self._refused(self._ledger(), "party_conflict")  # the payable, which comes after the receivable
		self._nothing_of_the_ledger(parties)

	def test_a_first_document_that_a_site_rule_refuses_leaves_no_party(self):
		self.assertEqual(self._post(self._stock_item())[0], "posted")
		parties = self._parties()
		rule = mock.patch(
			"erpnext.accounts.doctype.sales_invoice.sales_invoice.SalesInvoice.validate",
			side_effect=frappe.ValidationError("a site rule"),
		)
		with rule:
			self.assertEqual(self._post(self._ledger())[0], "permanently_rejected")
		self._nothing_of_the_ledger(parties)
		self.assertEqual(self._post(self._ledger())[0], "posted")

	def test_a_day_that_erpnext_would_refuse_stops_the_ledger_before_its_first_document(self):
		self.assertEqual(self._post(self._stock_item())[0], "posted")
		parties = self._parties()

		def very_old_bill(payload):
			payload["payables"][0]["postingDate"] = "1999-05-01"

		self._refused(self._ledger(very_old_bill), "closed_period")
		self._nothing_of_the_ledger(parties)

		period = frappe.get_doc(
			{
				"doctype": "Accounting Period",
				"period_name": "RTV90 closed",
				"company": self.company,
				"start_date": self.today,
				"end_date": self.today,
				"closed_documents": [{"document_type": "Purchase Invoice", "closed": 1}],
			}
		).insert(ignore_permissions=True)
		self._refused(self._ledger(), "closed_period")
		self._nothing_of_the_ledger(parties)
		period.delete(ignore_permissions=True)

		frappe.db.set_value("Company", self.company, "accounts_frozen_till_date", self.today)
		self._refused(self._ledger(), "closed_period")
		self._nothing_of_the_ledger(parties)
		frappe.db.set_value("Company", self.company, "accounts_frozen_till_date", None)
		self.assertEqual(self._post(self._ledger())[0], "posted")

	def test_an_account_erpnext_never_takes_stops_the_ledger_before_its_first_document(self):
		self.assertEqual(self._post(self._stock_item())[0], "posted")
		parties = self._parties()
		expense = frappe.db.get_value(
			"Account",
			{
				"company": self.company,
				"root_type": "Expense",
				"is_group": 0,
				"account_type": ["not in", ["Stock Adjustment", "Stock", "Temporary"]],
			},
		)

		def rent(payload):
			payload["journalLines"][0]["accountRef"] = expense

		self._refused(self._ledger(rent), "account_not_allowed")
		self._nothing_of_the_ledger(parties)
		frappe.db.set_value("Account", self.cash, "freeze_account", "Yes")
		self._refused(self._ledger(), "account_not_allowed")
		self._nothing_of_the_ledger(parties)
		frappe.db.set_value("Company", self.company, "role_allowed_for_frozen_entries", "Accounts Manager")
		self._refused(self._ledger(), "account_not_allowed")
		self._nothing_of_the_ledger(parties)

	def test_a_frozen_account_takes_the_ledger_when_the_company_exempts_the_opening_writer(self):
		self.assertEqual(self._post(self._stock_item())[0], "posted")
		frappe.db.set_value("Account", self.cash, "freeze_account", "Yes")
		frappe.db.set_value("Company", self.company, "role_allowed_for_frozen_entries", "RT Opening Writer")
		self.assertEqual(self._post(self._ledger())[0], "posted")

	def test_a_party_or_bill_erpnext_would_refuse_stops_the_ledger_before_its_first_document(self):
		self.assertEqual(self._post(self._stock_item())[0], "posted")
		frappe.db.set_single_value("Accounts Settings", "check_supplier_invoice_uniqueness", 1)
		parties = self._parties()

		def one_bill_twice(payload):
			(row,) = payload["payables"]
			half = {**row, "outstandingAmount": "100"}
			payload["payables"] = [half, {**half, "rowRef": OTHER_ROW}]

		self._refused(self._ledger(one_bill_twice), "bill_number_repeated")
		self._nothing_of_the_ledger(parties)

		group = frappe.db.get_value("Supplier Group", {"is_group": 0}, "name")
		supplier = frappe.get_doc(
			{
				"doctype": "Supplier",
				"supplier_name": "RT1703 Bench Supplier",
				"supplier_group": group,
				"rt_supplier_ref": SUPPLIER_REF,
			}
		).insert(ignore_permissions=True)
		for blocked in ({"disabled": 1}, {"is_frozen": 1}, {"on_hold": 1, "hold_type": "Invoices"}):
			with self.subTest(blocked):
				supplier.db_set(blocked)
				self._refused(self._ledger(), "party_not_allowed")
				self._nothing_of_the_ledger(parties + 1)
				supplier.db_set(
					dict.fromkeys(blocked, 0) | ({"hold_type": ""} if "on_hold" in blocked else {})
				)
		self.assertEqual(self._post(self._ledger())[0], "posted")

	# ------------------------------------------------------------------ the look

	def _the_look_follows_every_state(self):
		self.assertEqual(self._look(), {})
		self.assertEqual(self._post(self._stock_item())[0], "posted")
		self.assertEqual(self._post(self._ledger())[0], "posted")
		look = self._look()
		print(f"RTV-90 bench look: {look}")
		self.assertEqual(
			{part: (doctype, state) for part, (doctype, _, state) in look.items()},
			{
				"opening_stock": ("Stock Reconciliation", "submitted"),
				"opening_ledgerreceivable": ("Sales Invoice", "submitted"),
				"opening_ledgerpayable": ("Purchase Invoice", "submitted"),
				"opening_ledgerjournal": ("Journal Entry", "submitted"),
			},
		)
		frappe.get_doc("Journal Entry", look["opening_ledgerjournal"][1]).cancel()
		frappe.get_doc("Stock Reconciliation", look["opening_stock"][1]).cancel()
		self.assertEqual(set(self._look()), {"opening_ledgerreceivable", "opening_ledgerpayable"})

	def test_the_look_follows_every_state(self):
		self._the_look_follows_every_state()

	def test_the_look_follows_every_state_with_the_immutable_ledger(self):
		frappe.db.set_single_value("Accounts Settings", "enable_immutable_ledger", 1)
		frappe.clear_cache()
		self._the_look_follows_every_state()

	def test_the_look_tells_a_draft_from_one_erpnext_still_works_on(self):
		self.assertEqual(self._post(self._stock_item())[0], "posted")
		name = self._look()["opening_stock"][1]
		frappe.db.set_value("Stock Reconciliation", name, "docstatus", 0)
		self.assertEqual(self._look()["opening_stock"][2], "draft")
		doc = frappe.get_doc("Stock Reconciliation", name)
		doc.lock()
		self.addCleanup(doc.unlock)
		self.assertEqual(self._look()["opening_stock"][2], "in_progress")
		doc.unlock()
		self.assertEqual(self._look()["opening_stock"][2], "draft")
		frappe.db.sql(
			"""insert into `tabSubmission Queue` (name, ref_doctype, ref_docname, status)
			values ('rtv90-queue', 'Stock Reconciliation', %s, 'Queued')""",
			name,
		)
		self.assertEqual(self._look()["opening_stock"][2], "in_progress")

	def test_the_look_is_whole_or_an_error(self):
		from retail_tower_erpnext_connector.connector.supplier_balance import frappe_glue

		self.assertEqual(self._post(self._stock_item())[0], "posted")
		self.assertEqual(frappe_glue.FrappeBalanceSource().opening_documents("another-source"), ())
		with mock.patch.object(frappe_glue, "MAX_OPENING_DOCUMENTS", 0):
			with self.assertRaises(frappe_glue.TooManyOpeningDocuments):
				self._look()
		name = self._look()["opening_stock"][1]
		frappe.db.set_value("Stock Reconciliation", name, "rt_external_id", "opening_stock:by-hand")
		with self.assertRaises(ValueError):
			self._look()
		frappe.db.set_value("Stock Reconciliation", name, "rt_external_id", f"openingXstock:{PART}")
		self.assertEqual(self._look(), {})

	# ------------------------------------------------------------------ a ledger that stopped halfway

	def test_a_ledger_that_stopped_halfway_finishes_when_it_is_offered_again(self):
		from retail_tower_erpnext_connector.connector.posting.frappe_opening_port import FrappeOpeningPort
		from retail_tower_erpnext_connector.connector.posting.opening_flow import OpeningRefused

		self.assertEqual(self._post(self._stock_item())[0], "posted")
		submit = FrappeOpeningPort.submit

		def stops_at_the_payable(port, payload):
			if payload["doctype"] == "Purchase Invoice":
				raise OpeningRefused("invalid_shape", "a site rule")
			return submit(port, payload)

		with mock.patch.object(FrappeOpeningPort, "submit", stops_at_the_payable):
			outcome, ack = self._post(self._ledger())
		self.assertEqual(outcome, "reconciliation_required", ack)
		self.assertEqual(set(self._look()), {"opening_stock", "opening_ledgerreceivable"})
		outcome, ack = self._post(self._ledger())
		self.assertEqual(outcome, "posted", ack)
		self.assertEqual(len(self._look()), 4)
		self.assertEqual(self._count("Sales Invoice", f"opening_ledger:{BATCH}#receivable:{ROW}"), 1)
		self.assertEqual(frappe.db.count("Customer", {"rt_customer_ref": CUSTOMER_REF}), 1)
		self.assertEqual(self._temporary_balance(), Decimal(0))
