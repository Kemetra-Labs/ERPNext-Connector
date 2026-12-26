# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1703 bench evidence: opening balances on a REAL ERPNext v16 site, through ERPNext's own opening documents.

The unit tests (``tests/posting/test_opening_flow.py``) prove every branch against a fake port. This module runs
both legs with the real :class:`FrappeOpeningPort`, so ERPNext itself writes the documents and the GL:

* ``opening_stock``: one submitted Stock Reconciliation "Opening Stock" at the cutover date; its Stock Ledger
  Entry leaves the declared quantity at the declared valuation rate and credits Temporary Opening by the value;
* a later stock issue of that Item is valued from the opening layer (the FIFO layer a sale's COGS is taken from);
* ``opening_ledger``: an opening Sales Invoice (Customer mirrored by ``rt_customer_ref``), an opening Purchase
  Invoice (Supplier mirrored by ``rt_supplier_ref``), both ``is_opening = Yes`` with their whole amount
  outstanding, and one Journal Entry "Opening Entry" for the residual balances;
* Temporary Opening ends at zero;
* a replay of both work items echoes the same documents and creates nothing;
* a batch that would leave Temporary Opening non-zero is refused before anything is submitted;
* every document and party mirror is written by the ``RT Opening Writer`` service user that
  ``site_ops.ensure_opening_writer`` provisions (least role set, ERPNext's own permission checks apply), the
  poller's session user is restored, and a site without that identity posts nothing.

Isolation as in ``test_purchase_receipt_db``: the test transaction with ``frappe.db.commit`` patched to a no-op,
rolled back in cleanup. Runs only on a bench (``bench --site <site> run-tests``); without a connected site it skips.
"""

import unittest
from decimal import Decimal
from unittest import mock

try:
	import frappe
except ImportError:  # the frappe-free unit-test environment
	frappe = None

ITEM = "RT1703-OPEN"
SOURCE = "rt1703-bench-test"
BATCH = "0d170300-0000-7000-8000-000000000001"
PART = "0d170300-0000-7000-8000-000000000002"
CUSTOMER_REF = "0d170300-0000-7000-8000-000000000003"
SUPPLIER_REF = "0d170300-0000-7000-8000-000000000004"
LONE_BATCH = "0d170300-0000-7000-8000-000000000005"


def _connected_site() -> bool:
	return frappe is not None and bool(getattr(getattr(frappe, "local", None), "site", None))


class _Client:
	def __init__(self):
		self.acks = []

	def ack_outcome(self, ref, request, idempotency_key=None):
		self.acks.append(request.to_wire())


class _Store:
	def __init__(self):
		self.recorded = {}

	def get_document_ref(self, key):
		return self.recorded.get(key)

	def record_posted(self, key, ref):
		self.recorded[key] = ref


def _first(doctype, filters):
	names = frappe.get_all(doctype, filters=filters, pluck="name", order_by="name asc", limit=1)
	return names[0] if names else None


class OpeningBenchCase(unittest.TestCase):
	"""The site fixtures and the two work items; it has no tests of its own (also used by the recovery tests)."""

	def setUp(self):
		if not _connected_site():
			self.skipTest("needs a bench site with the app installed (bench run-tests)")
		from retail_tower_erpnext_connector.provisioner import site_ops
		from retail_tower_erpnext_connector.tests.test_provisioner_site_ops_db import WIZARD_ARGS

		if not site_ops.inspect()["setup_complete"]:
			site_ops.setup_wizard(WIZARD_ARGS)  # not undoable: only on a site that is not set up yet
		companies = frappe.get_all("Company", pluck="name")
		if len(companies) != 1:
			self.skipTest("the site does not have exactly one Company")
		self.company = companies[0]
		self.addCleanup(frappe.clear_cache)  # after the rollback: the writer's role rows and user are cached
		self.addCleanup(frappe.db.rollback)
		patcher = mock.patch.object(frappe.db, "commit", lambda *args, **kwargs: None)
		patcher.start()
		self.addCleanup(patcher.stop)
		self.currency = frappe.db.get_value("Company", self.company, "default_currency")
		self.today = frappe.utils.today()
		self.warehouse = _first("Warehouse", {"company": self.company, "is_group": 0})
		self.temporary = _first(
			"Account", {"company": self.company, "account_type": "Temporary", "is_group": 0}
		)
		self.cash = _first("Account", {"company": self.company, "account_type": "Cash", "is_group": 0})
		self.equity = _first(
			"Account",
			{
				"company": self.company,
				"root_type": "Equity",
				"is_group": 0,
				"account_type": ["!=", "Temporary"],
			},
		)
		if not (self.warehouse and self.temporary and self.cash and self.equity):
			self.skipTest("the chart has no warehouse, Temporary Opening, Cash or Equity account")
		if self._temporary_balance() != 0:
			self.skipTest("Temporary Opening is not zero on this site before the test")
		self.ops = site_ops
		self.writer = site_ops.ensure_opening_writer({"company": self.company})
		print(f"RT-1703 bench opening writer: {self.writer}")
		if not frappe.db.exists("Item", ITEM):
			frappe.get_doc(
				{
					"doctype": "Item",
					"item_code": ITEM,
					"item_name": ITEM,
					"item_group": frappe.db.get_value(
						"Item Group", {"is_group": 0}, "name", order_by="name asc"
					),
					"stock_uom": "Nos",
					"is_stock_item": 1,
					"valuation_method": "FIFO",
				}
			).insert(ignore_permissions=True, set_name=ITEM)

	def _temporary_balance(self):
		from retail_tower_erpnext_connector.connector.posting.frappe_opening_port import FrappeOpeningPort

		return FrappeOpeningPort().balance(self.company, self.temporary)

	def _wire(self, kind, external_id, body, payload, ref):
		from retail_tower_erpnext_connector.connector.posting import contracts as c

		return c.PostingWorkItem.from_wire(
			{
				"workItemRef": ref,
				"kind": kind,
				"sourceSystem": SOURCE,
				"externalId": external_id,
				"payloadHash": "d" * 64,
				"businessDate": self.today,
				"itemCursor": "c-1",
				body: payload,
			}
		)

	def _stock_item(self):
		return self._wire(
			"opening_stock",
			f"opening_stock:{PART}",
			"openingStock",
			{
				"batchRef": BATCH,
				"partRef": PART,
				"partIndex": 1,
				"partCount": 1,
				"storeId": "0d170300-0000-7000-8000-0000000000aa",
				"warehouseRef": {"doctype": "Warehouse", "name": self.warehouse},
				"currencyCode": self.currency,
				"lines": [
					{
						"lineRef": "L1",
						"erpnextItemRef": {"doctype": "Item", "name": ITEM},
						"quantity": "40",
						"unit": "Nos",
						"valuationRate": "12.5",
					}
				],
			},
			"0d170300-0000-7000-8000-0000000000b1",
		)

	def _invoice(self, row_ref, party_ref, party_name, amount, number):
		return {
			"rowRef": row_ref,
			"partyRef": party_ref,
			"partyName": party_name,
			"legacyInvoiceNumber": number,
			"postingDate": self.today,
			"dueDate": frappe.utils.add_days(self.today, 30),
			"outstandingAmount": amount,
		}

	def _ledger_item(self):
		# Temporary Opening: stock -500, receivable -300, payable +200, journal balancing row +600 = 0.
		return self._wire(
			"opening_ledger",
			f"opening_ledger:{BATCH}",
			"openingLedger",
			{
				"batchRef": BATCH,
				"currencyCode": self.currency,
				"stockParts": [f"opening_stock:{PART}"],
				"receivables": [self._invoice("R1", CUSTOMER_REF, "RT1703 Bench Customer", "300", "OLD-S-1")],
				"payables": [self._invoice("P1", SUPPLIER_REF, "RT1703 Bench Supplier", "200", "OLD-P-1")],
				"journalLines": [
					{"lineRef": "J1", "accountRef": self.cash, "debit": "1000", "credit": "0"},
					{"lineRef": "J2", "accountRef": self.equity, "debit": "0", "credit": "1600"},
				],
				"accountant": {"name": "Bench Accountant", "signedOn": self.today, "fileSha256": "e" * 64},
			},
			"0d170300-0000-7000-8000-0000000000b2",
		)

	def _post(self, item, store=None):
		from retail_tower_erpnext_connector.connector.posting.frappe_opening_port import FrappeOpeningPort
		from retail_tower_erpnext_connector.connector.posting.opening_posting import post_opening_work_item
		from retail_tower_erpnext_connector.connector.posting.uom import UomMap

		client = _Client()
		user = frappe.session.user
		outcome = post_opening_work_item(
			item,
			client=client,
			store=store or _Store(),
			port=FrappeOpeningPort(),
			uom_map=UomMap({"Nos": "Nos"}),
		)
		self.assertEqual(frappe.session.user, user)  # the write identity never leaks past the post
		return outcome, client.acks[-1]

	def _count(self, doctype, external_id):
		return frappe.db.count(doctype, {"rt_source_system": SOURCE, "rt_external_id": external_id})


class TestOpeningBalancesOnBench(OpeningBenchCase):
	def test_opening_stock_and_ledger_post_through_erpnext_opening_documents_and_end_at_zero(self):
		outcome, ack = self._post(self._stock_item())
		self.assertEqual(outcome, "posted", ack)
		sr = frappe.get_doc("Stock Reconciliation", ack["documentRef"]["name"])
		self.assertEqual((sr.docstatus, sr.purpose, sr.expense_account), (1, "Opening Stock", self.temporary))
		(sle,) = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_type": "Stock Reconciliation", "voucher_no": sr.name, "is_cancelled": 0},
			fields=["qty_after_transaction", "valuation_rate", "stock_value_difference"],
		)
		print(f"RT-1703 bench opening SLE: {sle}")
		self.assertEqual(Decimal(str(sle["qty_after_transaction"])), Decimal("40"))
		self.assertEqual(Decimal(str(sle["valuation_rate"])), Decimal("12.5"))
		self.assertEqual(self._temporary_balance(), Decimal("-500"))

		outcome, ack = self._post(self._ledger_item())
		self.assertEqual(outcome, "posted", ack)
		self.assertEqual(ack["documentRef"]["doctype"], "Journal Entry")
		je = frappe.get_doc("Journal Entry", ack["documentRef"]["name"])
		self.assertEqual((je.docstatus, je.voucher_type, je.is_opening), (1, "Opening Entry", "Yes"))
		# RTV-139: the accountant's name is where the form and the ledger show it; ERPNext hides `user_remark`.
		signed = "Opening balances signed by Bench Accountant"
		self.assertEqual(je.remark, signed)
		ledger = frappe.get_all("GL Entry", filters={"voucher_no": je.name}, pluck="remarks")
		self.assertEqual(set(ledger), {signed})
		si_name = _first(
			"Sales Invoice", {"rt_source_system": SOURCE, "rt_external_id": ["like", "%#receivable:R1"]}
		)
		pi_name = _first(
			"Purchase Invoice", {"rt_source_system": SOURCE, "rt_external_id": ["like", "%#payable:P1"]}
		)
		si = frappe.get_doc("Sales Invoice", si_name)
		pi = frappe.get_doc("Purchase Invoice", pi_name)
		print(
			f"RT-1703 bench opening SI {si.name} {si.outstanding_amount}, PI {pi.name} {pi.outstanding_amount}"
		)
		self.assertEqual((si.docstatus, si.is_opening), (1, "Yes"))
		self.assertEqual(Decimal(str(si.outstanding_amount)), Decimal("300"))
		self.assertEqual(frappe.db.get_value("Customer", si.customer, "rt_customer_ref"), CUSTOMER_REF)
		self.assertEqual((pi.docstatus, pi.is_opening, pi.bill_no), (1, "Yes", "OLD-P-1"))
		self.assertEqual(Decimal(str(pi.outstanding_amount)), Decimal("200"))
		self.assertEqual(frappe.db.get_value("Supplier", pi.supplier, "rt_supplier_ref"), SUPPLIER_REF)
		self.assertEqual(self._temporary_balance(), Decimal(0))

		# A later issue is valued from the opening layer: the FIFO layer a sale's COGS is taken from.
		issue = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"stock_entry_type": "Material Issue",
				"company": self.company,
				"items": [{"item_code": ITEM, "qty": 4, "s_warehouse": self.warehouse}],
			}
		)
		issue.insert(ignore_permissions=True)
		issue.submit()
		(out,) = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_type": "Stock Entry", "voucher_no": issue.name, "is_cancelled": 0},
			fields=["stock_value_difference"],
		)
		self.assertEqual(Decimal(str(out["stock_value_difference"])), Decimal("-50"))

		# A replay of both items echoes the same documents and creates nothing.
		# The journal carries its text the way an entry posted before RTV-139 did: it is still found and confirmed.
		frappe.db.set_value(
			"Journal Entry", je.name, {"custom_remark": 0, "remark": "", "user_remark": signed}
		)
		self.assertEqual(self._post(self._stock_item())[0], "posted")
		again, ack2 = self._post(self._ledger_item())
		self.assertEqual((again, ack2["documentRef"]["name"]), ("posted", je.name))
		self.assertEqual(self._count("Stock Reconciliation", f"opening_stock:{PART}"), 1)
		self.assertEqual(self._count("Journal Entry", f"opening_ledger:{BATCH}#journal"), 1)
		self.assertEqual(self._count("Sales Invoice", f"opening_ledger:{BATCH}#receivable:R1"), 1)
		self.assertEqual(self._count("Purchase Invoice", f"opening_ledger:{BATCH}#payable:P1"), 1)
		self.assertEqual(frappe.db.count("Customer", {"rt_customer_ref": CUSTOMER_REF}), 1)

		# Every write ran as the opening write identity, never as the poller's user.
		from retail_tower_erpnext_connector.connector.posting.opening_writer import SERVICE_USER

		owners = {
			frappe.db.get_value(doctype, name, "owner")
			for doctype, name in (
				("Stock Reconciliation", sr.name),
				("Sales Invoice", si.name),
				("Purchase Invoice", pi.name),
				("Journal Entry", je.name),
				("Customer", si.customer),
				("Supplier", pi.supplier),
			)
		}
		self.assertEqual(owners, {SERVICE_USER})
		self.assertEqual(self.ops.ensure_opening_writer({"company": self.company})["applied"], [])

	def test_the_largest_part_posts_at_once_and_not_in_a_background_job(self):
		"""RTV-89: ERPNext queues a Stock Reconciliation of more than 100 rows, so Backend-Core cuts parts at 100."""
		wire = {}
		with mock.patch.object(self, "_wire", lambda *args: wire.update(args=args)):
			self._stock_item()
		kind, external_id, body, payload, ref = wire["args"]
		(line,) = payload["lines"]
		payload["lines"] = []
		for n in range(100):
			doc = frappe.copy_doc(frappe.get_doc("Item", ITEM))
			doc.item_code = doc.item_name = f"{ITEM}-{n:03d}"
			doc.insert(ignore_permissions=True, set_name=doc.item_code)
			item = {"doctype": "Item", "name": doc.item_code}
			payload["lines"].append({**line, "lineRef": f"L{n}", "erpnextItemRef": item})
		outcome, ack = self._post(self._wire(kind, external_id, body, payload, ref))
		self.assertEqual(outcome, "posted", ack)
		self.assertEqual(self._temporary_balance(), Decimal("-50000"))

	def test_a_site_without_the_opening_write_identity_posts_nothing(self):
		from retail_tower_erpnext_connector.connector.posting.opening_writer import SERVICE_USER

		frappe.db.set_value("User", SERVICE_USER, "enabled", 0)
		outcome, ack = self._post(self._stock_item())
		self.assertEqual(outcome, "failed_transient", ack)
		self.assertEqual(self._count("Stock Reconciliation", f"opening_stock:{PART}"), 0)

	def test_a_batch_that_leaves_temporary_opening_non_zero_is_refused_before_anything_is_submitted(self):
		item = self._wire(
			"opening_ledger",
			f"opening_ledger:{LONE_BATCH}",
			"openingLedger",
			{
				"batchRef": LONE_BATCH,
				"currencyCode": self.currency,
				"stockParts": [],
				"receivables": [self._invoice("R9", CUSTOMER_REF, "RT1703 Bench Customer", "100", "OLD-S-9")],
				"payables": [],
				"journalLines": [],
				"accountant": {"name": "Bench Accountant", "signedOn": self.today, "fileSha256": "e" * 64},
			},
			"0d170300-0000-7000-8000-0000000000b3",
		)
		outcome, ack = self._post(item)
		self.assertEqual(outcome, "permanently_rejected", ack)
		self.assertTrue(ack["reason"]["message"].startswith("temporary_opening_not_zero"), ack)
		self.assertEqual(self._count("Sales Invoice", f"opening_ledger:{LONE_BATCH}#receivable:R9"), 0)
		self.assertEqual(self._temporary_balance(), Decimal(0))
