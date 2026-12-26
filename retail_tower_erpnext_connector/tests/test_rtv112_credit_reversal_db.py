# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-112 — the void and return of a credit sale, posted by the REAL glue on an ERPNext v16 site.

VAT is switched on and the Items are stocked, so every credit note reverses its share of the VAT and puts
stock back. The sale is 10 x 10.00: 40.00 cash, 60.00 owed by the payer. Each case posts the sale and its
reversal through ``frappe_glue.post_work_item`` and then reads ERPNext's own ledgers:

* the debt comes off the original invoice while the payer still owes at least the adjustment;
* otherwise (the payer already paid) the credit note keeps it as the payer's open credit;
* no credit note is ever left with an open amount for debt that was already taken off the original;
* a wrong payer or amounts that do not cover the lines are refused and post nothing.

Isolation: everything runs in the test transaction with ``frappe.db.commit`` patched to a no-op and is rolled
back in cleanup. Runs only on a bench (``bench run-tests``); otherwise it skips.
"""

from decimal import Decimal

from retail_tower_erpnext_connector.tests import test_vat_posting_db as vat

try:
	import frappe
except ImportError:  # the frappe-free unit-test environment
	frappe = None

PAYER = "RTV112 Bench Payer"
OTHER_PAYER = "RTV112 Bench Other Payer"
ITEM = vat.ITEMS[0]
LINE = "0d112000-0000-7000-8000-000000000001"
ADJUSTMENT = "1d112000-0000-4000-8000-000000000001"


class TestRtv112CreditReversalOnBench(vat.TestVatPostingOnBench):
	def setUp(self):
		super().setUp()
		for name in (PAYER, OTHER_PAYER):
			if not frappe.db.exists("Customer", name):
				frappe.get_doc(
					{
						"doctype": "Customer",
						"customer_name": name,
						"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}),
						"territory": frappe.db.get_value("Territory", {"is_group": 0}),
					}
				).insert(ignore_permissions=True, set_name=name)
		self._switch(True)

	# ------------------------------------------------------------------ work items

	def _sale_wire(self, external_id, *, cash="40.00", credit="60.00"):
		sale = {
			"saleRef": "22222222-2222-4222-8222-222222222112",
			"storeId": vat.STORE,
			"currencyCode": "EGP",
			"posTotal": "100.00",
			"occurredAt": "2026-06-01T10:00:00Z",
			"businessDate": "2026-06-01",
			"sourceSystem": "pos-pulse",
			"externalId": external_id,
			"lines": [
				{
					"lineRef": LINE,
					"lineName": ITEM,
					"unitPrice": "10.00",
					"currencyCode": "EGP",
					"quantity": "10",
					"lineAmount": "100.00",
					"taxAmount": None,
					"unit": "each",
					"erpnextItemRef": {"doctype": "Item", "name": ITEM},
				}
			],
			"responsibilities": [{"payerExternalRef": PAYER, "amount": credit, "sequence": 1}],
		}
		if Decimal(cash):
			sale["tenders"] = [{"method": "cash", "amount": cash}]
		return sale

	def _sell(self, external_id, **kw):
		item = self._work_item(
			_ref(external_id, 0), "sale_post", external_id, sale=self._sale_wire(external_id, **kw)
		)
		return self._post(item)

	def _void(self, external_id, adjustment, **kw):
		reversal = {"reversalKind": "void"}
		if adjustment:
			reversal["receivableAdjustment"] = {"adjustmentRef": ADJUSTMENT, "amount": adjustment}
		return self._reversal(external_id, 1, reversal, **kw)

	def _return(self, external_id, n, quantity, cash, adjustment, **kw):
		amount = f"{int(quantity) * 10}.00"
		reversal = {
			"reversalKind": "return",
			"returnLines": [{"lineRef": LINE, "quantity": quantity, "lineAmount": amount}],
		}
		if Decimal(cash):
			reversal["refundTenders"] = [{"method": "cash", "amount": cash}]
		if adjustment:
			reversal["receivableAdjustment"] = {"adjustmentRef": ADJUSTMENT, "amount": adjustment}
		return self._reversal(external_id, n, reversal, **kw)

	def _reversal(self, external_id, n, reversal, *, sale_kw=None, payer=None):
		sale = self._sale_wire(external_id, **(sale_kw or {}))
		if payer:
			sale["responsibilities"][0]["payerExternalRef"] = payer
		return self._work_item(
			_ref(external_id, n),
			"reversal",
			external_id,
			businessDate="2026-06-02",
			reversalOf={
				"sourceSystem": "pos-pulse",
				"externalId": external_id,
				"recordedAt": "2026-06-02T10:00:00Z",
				"businessDate": "2026-06-02",
				**reversal,
			},
			sale=sale,
		)

	def _pay(self, invoice, amount):
		from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

		entry = get_payment_entry("Sales Invoice", invoice.name, party_amount=float(amount))
		entry.reference_no = "RTV112"
		entry.reference_date = "2026-06-01"
		entry.posting_date = "2026-06-01"
		entry.insert(ignore_permissions=True)
		entry.submit()

	# ------------------------------------------------------------------ assertions

	def _outstanding(self, name):
		return Decimal(str(frappe.db.get_value("Sales Invoice", name, "outstanding_amount")))

	def _balance(self):
		from erpnext.accounts.utils import get_balance_on

		return Decimal(
			str(get_balance_on(party_type="Customer", party=PAYER, company=self.company))
		).quantize(vat.CENT)

	def _assert_note(self, original, note, *, total, paid, original_left, held, balance_before):
		self.assertEqual((note.docstatus, note.is_return, note.customer), (1, 1, PAYER))
		self.assertEqual(note.return_against, original.name)
		self.assertEqual(Decimal(str(note.grand_total)), -Decimal(total))
		self.assertEqual(Decimal(str(note.paid_amount)), -Decimal(paid))
		self.assertEqual(self._outstanding(original.name), Decimal(original_left), "original invoice")
		self.assertEqual(self._outstanding(note.name), Decimal(held), "credit note")
		# the payer owes exactly (total reversed - cash handed back) less than before
		self.assertEqual(self._balance(), balance_before - (Decimal(total) - Decimal(paid)))
		gl = frappe.get_all(
			"GL Entry",
			filters={"voucher_no": note.name, "is_cancelled": 0},
			fields=["account", "debit", "credit"],
		)
		self.assertEqual(sum(_d(e.debit) for e in gl), sum(_d(e.credit) for e in gl))
		vat_back = sum(_d(e.debit) - _d(e.credit) for e in gl if "VAT" in e.account)
		net = Decimal(total) / Decimal("1.14")
		self.assertEqual(vat_back, Decimal(total) - net.quantize(vat.CENT), "VAT reversed")
		stock = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": note.name, "is_cancelled": 0},
			pluck="actual_qty",
		)
		self.assertEqual(sum(Decimal(str(q)) for q in stock), Decimal(total) / 10, "stock back")

	def _case(self, external_id, *, pay=None, sale_kw=None):
		sale_kw = sale_kw or {}
		original = self._sell(external_id, **sale_kw)
		if pay:
			self._pay(original, pay)
		return original, self._balance()

	# ------------------------------------------------------------------ the proof

	def test_void_of_a_partly_paid_sale_clears_the_debt(self):
		original, before = self._case("POS-V1-0001")
		note = self._post(self._void("POS-V1-0001", "60.00"))
		self._assert_note(
			original, note, total="100.00", paid="40.00", original_left="0", held="0", balance_before=before
		)

	def test_void_of_a_full_credit_sale_clears_the_debt(self):
		kw = {"cash": "0.00", "credit": "100.00"}
		original, before = self._case("POS-V2-0002", sale_kw=kw)
		note = self._post(self._void("POS-V2-0002", "100.00", sale_kw=kw))
		self._assert_note(
			original, note, total="100.00", paid="0", original_left="0", held="0", balance_before=before
		)

	def test_void_after_the_payer_got_another_receivable_account(self):
		original, before = self._case("POS-V5-0005")
		company, old_account = original.company, original.debit_to
		account = frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": "RTV112 Payer Receivable",
				"parent_account": frappe.db.get_value("Account", old_account, "parent_account"),
				"company": company,
				"account_type": "Receivable",
			}
		).insert(ignore_permissions=True)
		customer = frappe.get_doc("Customer", PAYER)
		customer.append("accounts", {"company": company, "account": account.name})
		customer.save(ignore_permissions=True)
		note = self._post(self._void("POS-V5-0005", "60.00"))
		self.assertEqual(note.debit_to, old_account)
		self._assert_note(
			original, note, total="100.00", paid="40.00", original_left="0", held="0", balance_before=before
		)

	def test_void_after_the_payer_paid_leaves_the_payer_a_credit(self):
		original, before = self._case("POS-V3-0003", pay="60.00")
		note = self._post(self._void("POS-V3-0003", "60.00"))
		self._assert_note(
			original,
			note,
			total="100.00",
			paid="40.00",
			original_left="0",
			held="-60.00",
			balance_before=before,
		)

	def test_void_after_a_part_payment_never_drives_the_original_below_zero(self):
		original, before = self._case("POS-V4-0004", pay="50.00")
		note = self._post(self._void("POS-V4-0004", "60.00"))
		self._assert_note(
			original,
			note,
			total="100.00",
			paid="40.00",
			original_left="10.00",
			held="-60.00",
			balance_before=before,
		)

	def test_a_return_split_between_cash_and_debt(self):
		original, before = self._case("POS-R1-0005")
		note = self._post(self._return("POS-R1-0005", 1, "5", "20.00", "30.00"))
		self._assert_note(
			original,
			note,
			total="50.00",
			paid="20.00",
			original_left="30.00",
			held="0",
			balance_before=before,
		)

	def test_returns_with_no_cash_back_succeed_one_after_the_other(self):
		kw = {"cash": "0.00", "credit": "100.00"}
		original, before = self._case("POS-R2-0006", sale_kw=kw)
		first = self._post(self._return("POS-R2-0006", 1, "3", "0.00", "30.00", sale_kw=kw))
		self._assert_note(
			original, first, total="30.00", paid="0", original_left="70.00", held="0", balance_before=before
		)
		before = self._balance()
		second = self._post(self._return("POS-R2-0006", 2, "2", "0.00", "20.00", sale_kw=kw))
		self._assert_note(
			original, second, total="20.00", paid="0", original_left="50.00", held="0", balance_before=before
		)

	def test_a_return_after_the_payer_paid_leaves_the_payer_a_credit(self):
		original, before = self._case("POS-R3-0007", pay="60.00")
		note = self._post(self._return("POS-R3-0007", 1, "5", "20.00", "30.00"))
		self._assert_note(
			original,
			note,
			total="50.00",
			paid="20.00",
			original_left="0",
			held="-30.00",
			balance_before=before,
		)

	def test_a_return_after_a_part_payment_keeps_the_credit_on_the_note(self):
		original, before = self._case("POS-R4-0008", pay="50.00")
		note = self._post(self._return("POS-R4-0008", 1, "5", "20.00", "30.00"))
		self._assert_note(
			original,
			note,
			total="50.00",
			paid="20.00",
			original_left="10.00",
			held="-30.00",
			balance_before=before,
		)

	def test_a_full_credit_return_after_the_payer_paid(self):
		kw = {"cash": "0.00", "credit": "100.00"}
		original, before = self._case("POS-R5-0009", sale_kw=kw, pay="90.00")
		note = self._post(self._return("POS-R5-0009", 1, "5", "0.00", "50.00", sale_kw=kw))
		self._assert_note(
			original,
			note,
			total="50.00",
			paid="0",
			original_left="10.00",
			held="-50.00",
			balance_before=before,
		)

	def test_a_return_of_only_free_goods_puts_stock_back_and_moves_no_money(self):
		free_line = "0d112000-0000-7000-8000-000000000002"
		free = {
			"lineRef": free_line,
			"lineName": ITEM,
			"unitPrice": "0.00",
			"currencyCode": "EGP",
			"quantity": "1",
			"lineAmount": "0.00",
			"taxAmount": None,
			"unit": "each",
			"erpnextItemRef": {"doctype": "Item", "name": ITEM},
		}
		sale = self._sale_wire("POS-R6-0013")
		sale["lines"].append(free)
		original = self._post(self._work_item(_ref("POS-R6-0013", 0), "sale_post", "POS-R6-0013", sale=sale))
		before = self._balance()
		note = self._post(
			self._work_item(
				_ref("POS-R6-0013", 1),
				"reversal",
				"POS-R6-0013",
				businessDate="2026-06-02",
				reversalOf={
					"sourceSystem": "pos-pulse",
					"externalId": "POS-R6-0013",
					"reversalKind": "return",
					"recordedAt": "2026-06-02T10:00:00Z",
					"businessDate": "2026-06-02",
					"returnLines": [{"lineRef": free_line, "quantity": "1", "lineAmount": "0.00"}],
				},
				sale=sale,
			)
		)
		self.assertEqual((note.docstatus, note.is_return, note.customer), (1, 1, PAYER))
		self.assertEqual(Decimal(str(note.grand_total)), Decimal(0))
		self.assertEqual(self._outstanding(original.name), Decimal("60.00"))
		self.assertEqual(self._outstanding(note.name), Decimal(0))
		self.assertEqual(self._balance(), before)
		stock = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": note.name, "is_cancelled": 0},
			pluck="actual_qty",
		)
		self.assertEqual(sum(_d(q) for q in stock), Decimal(1), "stock back")

	def test_a_replayed_credit_note_is_echoed_not_posted_again(self):
		self._case("POS-P1-0010")
		item = self._return("POS-P1-0010", 1, "5", "20.00", "30.00")
		first = self._post(item)
		self.assertEqual(self._post(item).name, first.name)
		self.assertEqual(
			self._outstanding(frappe.db.get_value("Sales Invoice", first.name, "return_against")),
			Decimal("30.00"),
		)

	def test_another_payer_than_the_invoice_is_refused(self):
		original, before = self._case("POS-X1-0011")
		reversal = self._void("POS-X1-0011", "60.00", payer=OTHER_PAYER)
		self._assert_refused(reversal, "not the Customer of the original invoice", original, before)

	def test_amounts_that_do_not_cover_the_lines_are_refused(self):
		original, before = self._case("POS-X2-0012")
		reversal = self._return("POS-X2-0012", 1, "5", "20.00", "20.00")
		self._assert_refused(reversal, "CoverageMismatch", original, before)

	def _assert_refused(self, work_item, message, original, before):
		outcome, client = self._offer(work_item)
		self.assertEqual(outcome, "permanently_rejected", client.acks)
		self.assertEqual(client.acks[-1]["reason"]["category"], "validation")
		self.assertIn(message, client.acks[-1]["reason"]["message"])
		self.assertFalse(frappe.db.exists("Sales Invoice", {"return_against": original.name}))
		self.assertEqual(self._balance(), before)


# The inherited VAT cases run in their own module.
for _name in [n for n in vars(vat.TestVatPostingOnBench) if n.startswith("test_")]:
	setattr(TestRtv112CreditReversalOnBench, _name, None)


def _d(value) -> Decimal:
	return Decimal(str(value)).quantize(vat.CENT)


def _ref(external_id: str, n: int) -> str:
	return f"11200000-0000-4000-8000-{external_id[-4:]}{n:08d}"
