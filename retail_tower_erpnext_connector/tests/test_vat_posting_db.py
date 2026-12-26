# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1688 (W10 I-9a, part 2) — VAT-inclusive sales and returns posted by the REAL glue on ERPNext v16.

``site_ops.ensure_vat`` turns the tenant's VAT switch on, then the Connector's own work items go through
``frappe_glue.post_work_item`` exactly as the poller sends them (builder, insert + submit, the RT-378
read-back, the Posting Log). It proves:

* a VAT sale (odd amounts, a visible discount, cash) is posted at exactly the POS total, fully paid,
  with ERPNext's net + VAT = that total and the VAT credited to *Output VAT 14%* in a balanced GL;
* a partial return of that sale carries the VAT row: the credit note equals the refund and reverses
  its share of the VAT, also after the switch is turned off (RTV-110);
* an Item that carries its own Item Tax Template is reported by the site check, and its VAT sale without a
  category is refused with nothing left behind, whatever ``add_taxes_from_item_tax_template`` says (RTV-106).
  A sale with a category posts at that category, and a return at the rate of its sale (RTV-134);
* RTV-134: zero-rated and exempt lines carry no VAT; their returns, voids and give-backs follow the sale, also
  after VAT is turned off; an undecided line is refused until it is repaired; a replay notices another rate; and
  a page waits while the site cannot tax it right;
* a sale posted while the switch was off is returned WITHOUT tax after the switch is turned on (a
  credit note copies its original's treatment).

Isolation: everything runs in the test transaction with ``frappe.db.commit`` patched to a no-op and
is rolled back in cleanup. Runs only on a bench (``bench run-tests``); otherwise it skips.
"""

import unittest
from decimal import Decimal
from unittest import mock

try:
	import frappe
except ImportError:  # the frappe-free unit-test environment
	frappe = None

from retail_tower_erpnext_connector.connector.posting.give_back_item import GIVE_BACK_ITEM_CODE

STORE = "7b1e2a3b-4c5d-4e6f-8a9b-0c1d2e3f1688"
CUSTOMER = "RT1688 Bench Customer"
ITEMS = ("RT1688-A", "RT1688-B")
LINE = {code: f"0d16880{i}-0000-7000-8000-00000000" for i, code in enumerate(ITEMS, start=1)}  # + 4 hex
CENT = Decimal("0.01")


def _connected_site() -> bool:
	return frappe is not None and bool(getattr(getattr(frappe, "local", None), "site", None))


def _d(value) -> Decimal:
	return Decimal(str(value)).quantize(CENT)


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


class _Client:
	def __init__(self):
		self.acks = []

	def ack_outcome(self, ref, request, idempotency_key):
		self.acks.append(request.to_wire())


class TestVatPostingOnBench(unittest.TestCase):
	treatments: dict = {}  # RTV-134: {item code: vatTreatment} of the sales a test builds  # noqa: RUF012

	def setUp(self):
		if not _connected_site():
			self.skipTest("needs a bench site with the app installed (bench run-tests)")
		from retail_tower_erpnext_connector.provisioner import site_ops
		from retail_tower_erpnext_connector.tests.bench_support import ensure_fiscal_year
		from retail_tower_erpnext_connector.tests.test_provisioner_site_ops_db import WIZARD_ARGS

		self.ops = site_ops
		if not site_ops.inspect()["setup_complete"]:
			site_ops.setup_wizard(WIZARD_ARGS)  # not undoable: only on a site that is not set up yet
		self.company = _posting_company()
		self.addCleanup(frappe.clear_cache)  # after the rollback: ERPNext caches the fiscal years
		self.addCleanup(frappe.db.rollback)
		patcher = mock.patch.object(frappe.db, "commit", lambda *args, **kwargs: None)
		patcher.start()
		self.addCleanup(patcher.stop)
		ensure_fiscal_year(2026)  # the fixed dates below
		self.warehouse = self._prepare_site()

	def _switch(self, registered):
		self.ops.ensure_vat({"company": self.company, "registered": registered})
		frappe.clear_cache()

	# ------------------------------------------------------------------ site fixtures (rolled back)

	def _give_back_item(self, group):
		"""As the app creates it on a migrate; a site set up after its install has none until the next one."""
		if not frappe.db.exists("Item", GIVE_BACK_ITEM_CODE):
			frappe.get_doc(
				{
					"doctype": "Item",
					"item_code": GIVE_BACK_ITEM_CODE,
					"item_name": GIVE_BACK_ITEM_CODE,
					"item_group": group,
					"stock_uom": "Nos",
					"is_stock_item": 0,
					"is_sales_item": 1,
				}
			).insert(ignore_permissions=True, set_name=GIVE_BACK_ITEM_CODE)

	def _prepare_site(self) -> str:
		company = self.company
		warehouse = frappe.get_all(
			"Warehouse",
			filters={"company": company, "is_group": 0},
			pluck="name",
			order_by="name asc",
			limit=1,
		)[0]
		group = frappe.db.get_value("Item Group", {"is_group": 0}, "name", order_by="name asc")
		for code in ITEMS:
			if not frappe.db.exists("Item", code):
				frappe.get_doc(
					{
						"doctype": "Item",
						"item_code": code,
						"item_name": code,
						"item_group": group,
						"stock_uom": "Nos",
						"is_stock_item": 1,
						"is_sales_item": 1,
						"valuation_rate": 5,
					}
				).insert(ignore_permissions=True, set_name=code)
		self._give_back_item(group)
		if not frappe.db.exists("Customer", CUSTOMER):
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
		receipt = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"stock_entry_type": "Material Receipt",
				"company": company,
				"set_posting_time": 1,
				"posting_date": "2026-01-02",
				"posting_time": "08:00:00",
				"items": [
					{
						"item_code": code,
						"qty": 50,
						"t_warehouse": warehouse,
						"basic_rate": 5,
						"uom": "Nos",
						"conversion_factor": 1,
					}
					for code in ITEMS
				],
			}
		)
		receipt.insert(ignore_permissions=True)
		receipt.submit()
		return warehouse

	# ------------------------------------------------------------------ work items

	def _sale(self, external_id):
		def line(code, unit, qty, amount):
			category = {"vatTreatment": self.treatments[code]} if code in self.treatments else {}
			return {
				**category,
				"lineRef": f"{LINE[code]}{external_id[-4:]}",
				"lineName": code,
				"unitPrice": unit,
				"currencyCode": "EGP",
				"quantity": qty,
				"lineAmount": amount,
				"taxAmount": None,
				"unit": "each",
				"erpnextItemRef": {"doctype": "Item", "name": code},
			}

		# 3 x 10.49 = 31.47, plus 2 x 9.99 with 1.00 off (18.98) = 50.45
		return {
			"saleRef": f"22222222-2222-4222-8222-22222222{external_id[-4:]}",
			"storeId": STORE,
			"currencyCode": "EGP",
			"posTotal": "50.45",
			"occurredAt": "2026-06-01T10:00:00Z",
			"businessDate": "2026-06-01",
			"sourceSystem": "pos-pulse",
			"externalId": external_id,
			"lines": [line("RT1688-A", "10.49", "3", "31.47"), line("RT1688-B", "9.99", "2", "18.98")],
			"tenders": [{"method": "cash", "amount": "50.45"}],
		}

	def _work_item(self, ref, kind, external_id, **extra):
		from retail_tower_erpnext_connector.connector.posting import contracts as c

		return c.PostingWorkItem.from_wire(
			{
				"workItemRef": ref,
				"kind": kind,
				"sourceSystem": "pos-pulse",
				"externalId": external_id,
				"payloadHash": "c" * 64,
				"businessDate": "2026-06-01",
				"itemCursor": f"c-{ref[-4:]}",
				"sale": self._sale(external_id),
				**extra,
			}
		)

	def _return(self, ref, external_id, line_code, qty, amount, **line):
		sale_line = next(line for line in self._sale(external_id)["lines"] if line["lineName"] == line_code)
		refund = str(Decimal(amount) + Decimal(line.get("promotionGiveBackAmount", "0")))
		reversal = {
			"sourceSystem": "pos-pulse",
			"externalId": external_id,
			"reversalKind": "return",
			"recordedAt": "2026-06-05T09:10:00Z",
			"businessDate": "2026-06-05",
			"returnLines": [{"lineRef": sale_line["lineRef"], "quantity": qty, "lineAmount": amount, **line}],
			"refundTenders": [{"method": "cash", "amount": refund}],
		}
		return self._work_item(ref, "reversal", external_id, reversalOf=reversal)

	def _void(self, ref, external_id):
		reversal = {
			"sourceSystem": "pos-pulse",
			"externalId": external_id,
			"reversalKind": "void",
			"recordedAt": "2026-06-05T09:10:00Z",
			"businessDate": "2026-06-05",
		}
		return self._work_item(ref, "reversal", external_id, reversalOf=reversal)

	def _post(self, work_item):
		outcome, client = self._offer(work_item)
		self.assertEqual(outcome, "posted", client.acks)
		return frappe.get_doc("Sales Invoice", client.acks[-1]["documentRef"]["name"])

	def _offer(self, work_item):
		from retail_tower_erpnext_connector.connector.posting import frappe_glue
		from retail_tower_erpnext_connector.connector.posting.frappe_store import FrappePostingLogStore
		from retail_tower_erpnext_connector.connector.posting.tender import TenderModeMap
		from retail_tower_erpnext_connector.connector.posting.uom import (
			PreResolvedWarehouse,
			StoreCustomerMap,
			UomMap,
		)

		client = _Client()
		outcome = frappe_glue.post_work_item(
			work_item,
			client=client,
			store=FrappePostingLogStore(),
			uom_map=UomMap({"each": "Nos"}),
			warehouses=PreResolvedWarehouse({STORE: {"doctype": "Warehouse", "name": self.warehouse}}),
			customers=StoreCustomerMap({STORE: CUSTOMER}),
			tenders=TenderModeMap({"cash": "Cash"}),
			correlation_id="rt1688-bench",
		)
		return outcome, client

	def _give_item_its_own_tax(self, code):
		template = frappe.get_doc(
			{
				"doctype": "Item Tax Template",
				"title": "RTV-106 5%",
				"company": self.company,
				"taxes": [{"tax_type": self._vat_account(), "tax_rate": 5}],
			}
		).insert(ignore_permissions=True)
		item = frappe.get_doc("Item", code)
		item.append("taxes", {"item_tax_template": template.name})
		item.save(ignore_permissions=True)
		frappe.clear_cache()
		return template.name

	# ------------------------------------------------------------------ checks

	def _vat_account(self):
		return self.ops.observe_vat(self.company).account

	def _assert_books(self, doc, total):
		self.assertEqual(doc.docstatus, 1)
		self.assertEqual(_d(doc.grand_total), Decimal(total))
		self.assertEqual(_d(doc.outstanding_amount), Decimal(0))
		gl = frappe.get_all(
			"GL Entry",
			filters={"voucher_no": doc.name, "is_cancelled": 0},
			fields=["account", "debit", "credit"],
		)
		self.assertEqual(sum(_d(e.debit) for e in gl), sum(_d(e.credit) for e in gl))
		return gl

	def _vat_in_gl(self, gl):
		account = self._vat_account()
		return sum((_d(e.credit) - _d(e.debit) for e in gl if e.account == account), Decimal(0))

	def _assert_split(self, doc, gl, total):
		"""Net + VAT is the POS total, give or take ERPNext's per-line rounding of the included tax: that
		cent (at most) goes to the Company's Round Off account, and the VAT row is what the VAT account got."""
		net, tax = _d(doc.net_total), _d(doc.total_taxes_and_charges)
		round_off = frappe.db.get_value("Company", self.company, "round_off_account")
		rounded = sum((_d(e.credit) - _d(e.debit) for e in gl if e.account == round_off), Decimal(0))
		print(
			f"RT-1688 bench {doc.name}: grand={doc.grand_total} net={doc.net_total} "
			f"tax={doc.total_taxes_and_charges} rounding_adjustment={doc.rounding_adjustment} "
			f"row={[(t.tax_amount, t.tax_amount_after_discount_amount, t.total) for t in doc.taxes]} "
			f"lines={[(i.amount, i.net_amount) for i in doc.items]} "
			f"gl={sorted((e.account, e.debit, e.credit) for e in gl)}"
		)
		self.assertLessEqual(abs(net + tax - Decimal(total)), CENT)
		self.assertEqual(Decimal(total) - net - tax, rounded)
		self.assertEqual(self._vat_in_gl(gl), tax)

	def _line_taxes(self, doc):
		"""Each line's Item Tax Template (its title) and the VAT rate ERPNext applied to it."""
		from retail_tower_erpnext_connector.connector.posting.vat_policy import effective_rate

		def title(name):
			return frappe.db.get_value("Item Tax Template", name, "title") if name else ""

		account = self._vat_account()
		return [
			(title(i.item_tax_template), effective_rate(i.item_tax_rate, account, "14")) for i in doc.items
		]

	# ------------------------------------------------------------------ the proof

	def test_a_vat_sale_and_its_return_post_at_the_pos_total_with_the_vat_split_out(self):
		self._switch(True)
		sale = self._post(
			self._work_item("16880000-0000-4000-8000-000000000001", "sale_post", "POS-1688-0001")
		)
		gl = self._assert_books(sale, "50.45")
		self.assertEqual(len(sale.taxes), 1)
		tax = _d(sale.total_taxes_and_charges)
		self._assert_split(sale, gl, "50.45")
		self.assertLessEqual(abs(tax - (Decimal("50.45") * 14 / 114).quantize(CENT)), CENT)
		# the line rates and amounts stay the VAT-inclusive prices Retail Tower sent
		self.assertEqual([_d(r.amount) for r in sale.items], [Decimal("31.47"), Decimal("18.98")])

		ret = self._post(
			self._return("16880000-0000-4000-8000-000000000002", "POS-1688-0001", "RT1688-A", "1", "10.49")
		)
		self.assertEqual(ret.is_return, 1)
		gl = self._assert_books(ret, "-10.49")
		self.assertEqual(len(ret.taxes), 1)
		ret_tax = _d(ret.total_taxes_and_charges)
		self._assert_split(ret, gl, "-10.49")
		self.assertLess(ret_tax, 0)

	def test_an_item_with_its_own_tax_is_reported_and_its_vat_sale_is_refused(self):
		from retail_tower_erpnext_connector.connector.posting import compatibility_glue

		self._switch(True)
		sold = "POS-1688-0007"
		self._post(self._work_item("16880000-0000-4000-8000-000000000007", "sale_post", sold))
		template = self._give_item_its_own_tax("RT1688-A")
		customers = {CUSTOMER}
		for n, flag in enumerate((0, 1), start=5):
			frappe.db.set_single_value("Accounts Settings", "add_taxes_from_item_tax_template", flag)
			frappe.clear_cache()
			with self.subTest(add_taxes_from_item_tax_template=flag):
				sources = compatibility_glue._tax_sources(self.company, customers, {})
				self.assertTrue(any(template in s for s in sources), sources)
				external_id = f"POS-1688-000{n}"
				outcome, client = self._offer(
					self._work_item(f"16880000-0000-4000-8000-00000000000{n}", "sale_post", external_id)
				)
				self.assertEqual(outcome, "permanently_rejected", client.acks)
				self.assertIn("item_tax_template", client.acks[-1]["reason"]["message"])
				self.assertFalse(frappe.db.exists("Sales Invoice", {"rt_external_id": external_id}))
				# RTV-134: a return of a sale posted before the assignment keeps the rate of its sale
				ref = f"16880000-0000-4000-8000-00000000001{n}"
				ret = self._post(self._return(ref, sold, "RT1688-A", "1", "10.49"))
				self.assertEqual(self._line_taxes(ret), [("", "14")])
				self.assertEqual(self._vat_in_gl(self._assert_books(ret, "-10.49")), Decimal("-1.29"))
		# RTV-134: a sale that says "standard" is standard, whatever its Item says
		self.treatments = dict.fromkeys(ITEMS, "standard")
		sale = self._post(
			self._work_item("16880000-0000-4000-8000-000000000008", "sale_post", "POS-1688-0008")
		)
		self.assertEqual(self._line_taxes(sale), [("", "14"), ("", "14")])

	def test_a_vat_sale_is_returned_with_its_vat_after_the_switch_is_turned_off(self):
		self._switch(True)
		sale = self._post(
			self._work_item("16880000-0000-4000-8000-000000000021", "sale_post", "POS-1688-0021")
		)
		self._switch(False)
		ret = self._post(
			self._return("16880000-0000-4000-8000-000000000022", "POS-1688-0021", "RT1688-A", "1", "10.49")
		)
		self._assert_books(ret, "-10.49")
		row = ("account_head", "rate", "included_in_print_rate")
		self.assertEqual(
			[[t.get(f) for f in row] for t in ret.taxes], [[t.get(f) for f in row] for t in sale.taxes]
		)
		self.assertEqual(Decimal(str(ret.taxes[0].tax_amount)).quantize(Decimal("0.01")), Decimal("-1.29"))
		self.assertFalse(ret.taxes_and_charges)
		# the switch stayed off: the next sale carries no VAT
		after = self._post(
			self._work_item("16880000-0000-4000-8000-000000000023", "sale_post", "POS-1688-0023")
		)
		self.assertEqual(len(after.taxes), 0)

	def test_a_sale_posted_with_the_switch_off_is_returned_without_tax(self):
		self._switch(False)
		sale = self._post(
			self._work_item("16880000-0000-4000-8000-000000000003", "sale_post", "POS-1688-0003")
		)
		self._assert_books(sale, "50.45")
		self.assertEqual(len(sale.taxes), 0)
		self._switch(True)
		ret = self._post(
			self._return("16880000-0000-4000-8000-000000000004", "POS-1688-0003", "RT1688-B", "1", "9.49")
		)
		self._assert_books(ret, "-9.49")
		self.assertEqual(len(ret.taxes), 0)

	# ------------------------------------------------------------------ RTV-134: a line's own category

	ZERO = ("RT VAT zero rated", "0")
	EXEMPT = ("RT VAT exempt", "N/A")
	STANDARD = ("", "14")

	def _sell(self, number, a, b):
		self.treatments = {"RT1688-A": a, "RT1688-B": b}
		ref = f"16880000-0000-4000-8000-00000000{number}"
		return self._work_item(ref, "sale_post", f"POS-1688-{number}")

	def _refund(self, number, sold, *args, **line):
		return self._return(f"16880000-0000-4000-8000-00000000{number}", f"POS-1688-{sold}", *args, **line)

	def test_only_the_standard_lines_of_a_mixed_sale_carry_vat(self):
		self._switch(True)
		for number, other in (("1340", self.ZERO), ("1345", self.EXEMPT)):
			treatment = "zero_rated" if other is self.ZERO else "exempt"
			with self.subTest(treatment=treatment):
				sale = self._post(self._sell(number, "standard", treatment))
				gl = self._assert_books(sale, "50.45")
				self.assertEqual(self._line_taxes(sale), [self.STANDARD, other])
				self.assertEqual(self._vat_in_gl(gl), Decimal("3.86"))  # of the 31.47 only
				self._assert_split(sale, gl, "50.45")
				n = int(number)
				back = self._post(self._refund(n + 1, number, "RT1688-B", "1", "9.49"))
				self.assertEqual(self._line_taxes(back), [other])
				self.assertEqual(self._vat_in_gl(self._assert_books(back, "-9.49")), 0)
				self._switch(False)  # a return follows its sale after VAT is turned off too
				back = self._post(self._refund(n + 2, number, "RT1688-A", "1", "10.49"))
				self.assertEqual(self._line_taxes(back), [self.STANDARD])
				self.assertEqual(self._vat_in_gl(self._assert_books(back, "-10.49")), Decimal("-1.29"))
				back = self._post(self._refund(n + 3, number, "RT1688-B", "1", "9.49"))
				self.assertEqual(self._line_taxes(back), [other])
				self.assertEqual(self._vat_in_gl(self._assert_books(back, "-9.49")), 0)
				self._switch(True)

	def test_a_sale_without_any_standard_line_has_no_vat_and_its_void_neither(self):
		self._switch(True)
		sale = self._post(self._sell("1350", "exempt", "zero_rated"))
		self.assertEqual(self._line_taxes(sale), [self.EXEMPT, self.ZERO])
		self.assertEqual(self._vat_in_gl(self._assert_books(sale, "50.45")), 0)
		self.assertEqual(_d(sale.net_total), Decimal("50.45"))
		note = self._post(self._void("16880000-0000-4000-8000-000000001351", "POS-1688-1350"))
		self.assertEqual(self._line_taxes(note), [self.EXEMPT, self.ZERO])
		self.assertEqual(self._vat_in_gl(self._assert_books(note, "-50.45")), 0)

	def test_a_give_back_follows_the_line_it_belongs_to(self):
		self._switch(True)
		self._post(self._sell("1355", "exempt", "standard"))
		sums = {"RT1688-A": (self.EXEMPT, Decimal(0)), "RT1688-B": (self.STANDARD, None)}
		for n, (code, (tax, booked)) in enumerate(sums.items(), start=1356):
			with self.subTest(code=code):
				work_item = self._refund(n, "1355", code, "1", "9.00", promotionGiveBackAmount="0.50")
				note = self._post(work_item)
				self.assertEqual(self._line_taxes(note), [tax, tax])
				held = self._vat_in_gl(self._assert_books(note, _d(note.grand_total)))
				self.assertEqual(held, _d(note.total_taxes_and_charges) if booked is None else booked)

	def test_an_undecided_line_is_refused_by_name_and_posts_once_repaired(self):
		self._switch(True)
		outcome, client = self._offer(self._sell("1360", "standard", "unclassified"))
		self.assertEqual(outcome, "permanently_rejected")
		self.assertIn("'RT1688-B' (not decided)", client.acks[-1]["reason"]["message"])
		self.assertFalse(frappe.db.exists("Sales Invoice", {"rt_external_id": "POS-1688-1360"}))
		sale = self._post(self._sell("1360", "standard", "exempt"))
		self.assertEqual(self._line_taxes(sale), [self.STANDARD, self.EXEMPT])
		# an invoice that exists is answered for, whatever the feed says of its category now
		undecided = self._sell("1360", "standard", "unclassified")
		self.assertEqual(self._offer(undecided)[0], "posted")
		# ... also when the run stopped before the Posting Log had it
		frappe.db.delete("Posting Log", {"external_id": "POS-1688-1360"})
		self.assertEqual(self._offer(undecided)[0], "posted")
		self.assertEqual(frappe.db.count("Sales Invoice", {"rt_external_id": "POS-1688-1360"}), 1)

	def test_with_vat_off_the_category_changes_nothing(self):
		self._switch(False)
		sale = self._post(self._sell("1365", "exempt", "unclassified"))
		self._assert_books(sale, "50.45")
		self.assertEqual(len(sale.taxes), 0)
		self.assertEqual([i.item_tax_template or "" for i in sale.items], ["", ""])

	def test_a_sale_with_an_invoice_is_answered_whatever_the_site_lacks_now(self):
		from retail_tower_erpnext_connector.connector.posting import frappe_glue
		from retail_tower_erpnext_connector.connector.posting.vat_policy import PageHeld

		self._switch(True)
		posted = self._sell("1390", "standard", "exempt")
		self._post(posted)
		waiting = self._sell("1391", "standard", "exempt")
		name = frappe.db.get_value("Item Tax Template", {"title": "RT VAT exempt", "company": self.company})
		frappe.db.set_value("Item Tax Template", name, "disabled", 1)
		with self.assertRaisesRegex(PageHeld, "POS-1688-1391"):
			frappe_glue.hold_page([posted, waiting])
		for logged in (True, False):
			with self.subTest(logged=logged):
				if not logged:  # the run stopped before the Posting Log had it
					frappe.db.delete("Posting Log", {"external_id": "POS-1688-1390"})
				frappe_glue.hold_page([posted])
				self.assertEqual(self._offer(posted)[0], "posted")
		self.assertEqual(frappe.db.count("Sales Invoice", {"rt_external_id": "POS-1688-1390"}), 1)

	def test_a_replay_notices_a_line_posted_at_another_rate(self):
		self._switch(True)
		sale = self._post(self._sell("1370", "standard", "zero_rated"))
		self.assertEqual(self._offer(self._sell("1370", "standard", "zero_rated"))[0], "posted")
		outcome, client = self._offer(self._sell("1370", "standard", "standard"))
		self.assertEqual(outcome, "reconciliation_required", client.acks)
		self.assertIn("line 2 VAT rate 0 is not the sent 14", client.acks[-1]["reason"]["message"])
		# an older feed without the field, and a template renamed since, change nothing
		title = sale.items[1].item_tax_template
		frappe.db.set_value("Item Tax Template", title, "title", "Renamed")
		self.assertEqual(self._offer(self._sell("1370", "standard", "zero_rated"))[0], "posted")
		self.treatments = {}
		again = self._work_item("16880000-0000-4000-8000-000000001370", "sale_post", "POS-1688-1370")
		self.assertEqual(self._offer(again)[0], "posted")

	def test_a_replayed_credit_note_must_be_taxed_as_its_sale(self):
		self._switch(True)
		self._post(self._sell("1380", "standard", "exempt"))
		self._post(self._sell("1385", "standard", "exempt"))
		notes = (
			self._refund(1381, "1380", "RT1688-A", "1", "10.49"),
			self._void("16880000-0000-4000-8000-000000001386", "POS-1688-1385"),
		)
		for work_item in notes:
			with self.subTest(kind=work_item.reversal_of.reversal_kind):
				note = self._post(work_item)
				self.assertEqual(self._offer(work_item)[0], "posted")
				frappe.db.set_value(
					"Sales Invoice Item", note.items[0].name, "item_tax_rate", self._other_rate()
				)
				outcome, client = self._offer(work_item)
				self.assertEqual(outcome, "reconciliation_required", client.acks)
				self.assertIn("line 1 VAT rate", client.acks[-1]["reason"]["message"])

	def _other_rate(self):
		return frappe.as_json({self._vat_account(): 5})

	def test_a_page_waits_while_the_site_cannot_tax_it(self):
		from retail_tower_erpnext_connector.connector.posting import frappe_glue
		from retail_tower_erpnext_connector.connector.posting.vat_policy import PageHeld

		self._switch(True)
		exempt = self._sell("1375", "standard", "exempt")
		self.treatments = {}
		plain = self._work_item("16880000-0000-4000-8000-000000001376", "sale_post", "POS-1688-1376")
		frappe_glue.hold_page([exempt, plain])
		frappe.db.set_single_value("Connector Settings", "vat_line_treatment_required", 1)
		frappe.clear_cache()
		with self.assertRaisesRegex(PageHeld, "POS-1688-1376"):
			frappe_glue.hold_page([exempt, plain])
		frappe_glue.hold_page([exempt])
		name = frappe.db.get_value("Item Tax Template", {"title": "RT VAT exempt", "company": self.company})
		frappe.db.set_value("Item Tax Template", name, "disabled", 1)
		with self.assertRaisesRegex(PageHeld, "RT VAT exempt"):
			frappe_glue.hold_page([exempt])
		outcome, client = self._offer(exempt)  # past the hold, it is offered again and never posted at 14%
		self.assertEqual(outcome, "failed_transient", client.acks)
		# VAT turned on after the page was let through: the site's mark counts for the invoice too
		outcome, client = self._offer(plain)
		self.assertEqual(outcome, "failed_transient", client.acks)
		self.assertFalse(frappe.db.exists("Sales Invoice", {"rt_external_id": "POS-1688-1376"}))
		self._switch(False)
		frappe_glue.hold_page([exempt, plain])  # VAT off: nothing waits
