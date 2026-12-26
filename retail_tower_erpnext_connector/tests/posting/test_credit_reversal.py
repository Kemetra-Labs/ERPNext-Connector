# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-112: the void and return of a credit sale (pure units, no frappe)."""

import dataclasses
from decimal import Decimal

import pytest

from retail_tower_erpnext_connector.connector.posting import contracts as c
from retail_tower_erpnext_connector.connector.posting import credit_reversal as cr
from retail_tower_erpnext_connector.connector.posting import tender as t
from retail_tower_erpnext_connector.connector.posting.return_builder import (
	MissingRefundTenders,
	ReturnResolvers,
	build_return_invoice,
)
from retail_tower_erpnext_connector.connector.posting.reversal_builder import build_reversing_invoice

_PAYER = "Acme Insurance"
_REF = "1d112000-0000-4000-8000-000000000001"
_LINE = "0d112000-0000-7000-8000-000000000001"
_MODES = t.TenderModeMap({"cash": "Cash"}).resolve


def _item(kind, *, cash, adjustment=None, quantity="10", refund=None, responsibilities=True):
	"""A reversal of a 10 x 10.00 sale paid ``cash`` with the rest owed by the payer."""
	reversal = {
		"sourceSystem": "pos-pulse",
		"externalId": "POS-1",
		"reversalKind": kind,
		"recordedAt": "2026-06-02T10:00:00Z",
		"businessDate": "2026-06-02",
	}
	if kind == "return":
		reversal["returnLines"] = [
			{"lineRef": _LINE, "quantity": quantity, "lineAmount": f"{int(quantity) * 10}.00"}
		]
		if refund:
			reversal["refundTenders"] = [{"method": "cash", "amount": refund}]
	if adjustment:
		reversal["receivableAdjustment"] = {"adjustmentRef": _REF, "amount": adjustment}
	sale = {
		"saleRef": "22222222-2222-4222-8222-222222222222",
		"storeId": "33333333-3333-4333-8333-333333333333",
		"currencyCode": "EGP",
		"posTotal": "100.00",
		"occurredAt": "2026-06-01T10:00:00Z",
		"businessDate": "2026-06-01",
		"sourceSystem": "pos-pulse",
		"externalId": "POS-1",
		"lines": [
			{
				"lineRef": _LINE,
				"lineName": "Item A",
				"unitPrice": "10.00",
				"currencyCode": "EGP",
				"quantity": "10",
				"lineAmount": "100.00",
				"taxAmount": None,
				"unit": "each",
				"erpnextItemRef": {"doctype": "Item", "name": "ITEM-A"},
			}
		],
	}
	if Decimal(cash):
		sale["tenders"] = [{"method": "cash", "amount": cash}]
	if responsibilities:
		owed = str(Decimal("100.00") - Decimal(cash))
		sale["responsibilities"] = [{"payerExternalRef": _PAYER, "amount": owed, "sequence": 1}]
	return c.PostingWorkItem.from_wire(
		{
			"workItemRef": "11111111-1111-4111-8111-111111111112",
			"kind": "reversal",
			"sourceSystem": "pos-pulse",
			"externalId": "POS-1",
			"payloadHash": "a" * 64,
			"businessDate": "2026-06-02",
			"itemCursor": "cursor-2",
			"reversalOf": reversal,
			"sale": sale,
		}
	)


def _warehouse(_store):
	return {"doctype": "Warehouse", "name": "Main - RT"}


def _void(item):
	return build_reversing_invoice(
		item, uom_for=lambda _u: "Nos", warehouse_for=_warehouse, customer_for=lambda _s: "Walk-in"
	)


def _return(item):
	return build_return_invoice(
		item,
		ReturnResolvers(
			uom_for=lambda _u: "Nos",
			warehouse_for=_warehouse,
			customer_for=lambda _s: "Walk-in",
			mode_of_payment_for=_MODES,
		),
	)


class TestParsing:
	@pytest.mark.parametrize(
		"raw",
		[
			{"adjustmentRef": "not-a-uuid", "amount": "1.00"},
			{"adjustmentRef": _REF, "amount": "0.00"},
			{"adjustmentRef": _REF, "amount": "-1.00"},
			{"adjustmentRef": _REF, "amount": 1},
			{"adjustmentRef": _REF},
			"x",
		],
	)
	def test_a_malformed_adjustment_is_a_parse_error(self, raw):
		with pytest.raises(ValueError):
			c.ReversalRef.from_wire(
				{
					"sourceSystem": "p",
					"externalId": "e",
					"reversalKind": "void",
					"receivableAdjustment": raw,
				}
			)

	def test_a_refund_never_carries_an_adjustment(self):
		with pytest.raises(ValueError, match="void or return"):
			c.ReversalRef.from_wire(
				{
					"sourceSystem": "p",
					"externalId": "e",
					"reversalKind": "refund",
					"receivableAdjustment": {"adjustmentRef": _REF, "amount": "1.00"},
				}
			)


class TestBuild:
	def test_a_void_goes_to_the_payer_and_pays_back_only_the_cash(self):
		doc = _void(_item("void", cash="40.00", adjustment="60.00"))
		assert (doc["customer"], doc["is_return"], doc["is_pos"]) == (_PAYER, 1, 1)
		assert [p["amount"] for p in doc["payments"]] == ["-40.00"]
		assert [r["amount"] for r in doc["items"]] == ["-100.00"]
		assert _REF in doc["remarks"]

	def test_a_full_credit_void_has_no_payment(self):
		doc = _void(_item("void", cash="0", adjustment="100.00"))
		assert "payments" not in doc
		assert "is_pos" not in doc

	def test_a_mixed_return(self):
		doc = _return(_item("return", cash="40.00", adjustment="30.00", quantity="5", refund="20.00"))
		assert (doc["customer"], doc["is_pos"]) == (_PAYER, 1)
		assert [p["amount"] for p in doc["payments"]] == ["-20.00"]

	def test_a_return_with_no_cash_back(self):
		doc = _return(_item("return", cash="0", adjustment="50.00", quantity="5"))
		assert doc["customer"] == _PAYER
		assert "payments" not in doc

	@pytest.mark.parametrize(
		"item",
		[
			_item("void", cash="40.00", adjustment="50.00"),
			_item("return", cash="40.00", adjustment="20.00", quantity="5", refund="20.00"),
		],
	)
	def test_cash_plus_adjustment_must_cover_the_reversed_lines(self, item):
		build = _void if item.reversal_of.reversal_kind == "void" else _return
		with pytest.raises(t.CoverageMismatch):
			build(item)

	def test_an_ordinary_return_still_needs_refund_tenders(self):
		with pytest.raises(MissingRefundTenders):
			_return(_item("return", cash="100.00", quantity="5", responsibilities=False))

	def test_a_credit_return_that_nothing_covers_is_refused(self):
		with pytest.raises(t.CoverageMismatch):
			_return(_item("return", cash="0", quantity="5"))

	def test_a_credit_return_of_only_free_goods_posts_no_money(self):
		item = _item("return", cash="0", quantity="5")
		(returned,) = item.reversal_of.return_lines
		free = dataclasses.replace(returned, line_amount="0.00")
		(line,) = item.sale.lines
		item = dataclasses.replace(
			item,
			sale=dataclasses.replace(
				item.sale, lines=(dataclasses.replace(line, unit_price="0.00", line_amount="0.00"),)
			),
			reversal_of=dataclasses.replace(item.reversal_of, return_lines=(free,)),
		)
		doc = _return(item)
		assert (doc["customer"], doc["is_return"]) == (_PAYER, 1)
		assert "payments" not in doc
		assert Decimal(doc["items"][0]["amount"]) == 0


class TestDebt:
	@pytest.mark.parametrize(
		("outstanding", "for_self"),
		[("60.00", 0), ("30.00", 0), ("29.99", 1), ("0", 1), ("-5.00", 1), (None, 1)],
	)
	def test_the_debt_comes_off_the_original_only_while_it_is_still_owed(self, outstanding, for_self):
		assert cr.outstanding_for_self(outstanding, Decimal("30.00")) == for_self

	def test_the_read_back_accepts_exactly_one_place(self):
		cr.assert_debt_lowered(
			for_self=0,
			adjustment=Decimal("30"),
			original_before=60,
			original_after=30.0,
			credit_note_outstanding=0,
		)
		cr.assert_debt_lowered(
			for_self=1,
			adjustment=Decimal("30"),
			original_before=0,
			original_after=0,
			credit_note_outstanding=-30.0,
		)

	@pytest.mark.parametrize(("after", "held"), [(30, -30), (60, 0), (0, 0)])
	def test_a_debt_left_or_counted_twice_is_drift(self, after, held):
		with pytest.raises(t.SettlementDrift):
			cr.assert_debt_lowered(
				for_self=0,
				adjustment=Decimal("30"),
				original_before=60,
				original_after=after,
				credit_note_outstanding=held,
			)

	def test_a_rounded_total_or_another_cash_amount_is_drift(self):
		totals = {"grand_total": -100.0, "paid_amount": -40.0}
		cr.assert_credit_note_amounts(totals, paid="-40.00", total="-100.00")
		for paid, total in (("-20.00", "-100.00"), ("-40.00", "-99.99")):
			with pytest.raises(t.SettlementDrift):
				cr.assert_credit_note_amounts(totals, paid=paid, total=total)
