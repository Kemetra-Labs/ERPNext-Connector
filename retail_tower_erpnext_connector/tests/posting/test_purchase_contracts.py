# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1692 — the four purchase bodies of posting feed 1.19.0-draft, parsed by ``PostingWorkItem.from_wire``.

Every body is strict (an unknown key is refused), exclusive to its kind, and carries the RT-1690 rules the
Connector enforces before it posts: an invoice's basis decides receipts versus warehouse, a payment's allocations
sum exactly to its amount and only a cash payment names a store. The four kinds are accepted, posted, and
advertised in the heartbeat (connector-health 1.4.0-draft, RT-1691).
"""

from __future__ import annotations

import copy

import pytest

from retail_tower_erpnext_connector.connector.health.heartbeat import (
	HELD_BACK_KINDS,
	advertised_work_item_kinds,
)
from retail_tower_erpnext_connector.connector.posting import contracts as c

WORK = "0192f0aa-0000-7000-8000-000000000001"
RECEIPT = "0192f0aa-0000-7000-8000-000000000002"
INVOICE = "0192f0aa-0000-7000-8000-000000000003"
LINE = "0192f0aa-0000-7000-8000-000000000004"
STORE = "0192f0aa-0000-7000-8000-000000000005"
SUPPLIER = {
	"supplierRef": "0192f0aa-0000-7000-8000-000000000006",
	"name": "Nile Foods",
	"taxRegistrationNumber": None,
}
ITEM = {"doctype": "Item", "name": "TEA-100"}
WAREHOUSE = {"doctype": "Warehouse", "name": "Store 1 - RT"}


def _item(kind: str, external_id: str, body: str, payload: dict) -> dict:
	return {
		"workItemRef": WORK,
		"kind": kind,
		"sourceSystem": "retail-tower",
		"externalId": external_id,
		"payloadHash": "a" * 64,
		"businessDate": "2026-12-03",
		"itemCursor": "c-1",
		body: payload,
	}


def receipt_wire() -> dict:
	return _item(
		"purchase_receipt",
		f"goods_receipt:{RECEIPT}",
		"purchaseReceipt",
		{
			"receiptRef": RECEIPT,
			"storeId": STORE,
			"supplier": dict(SUPPLIER),
			"recordedAt": "2026-12-03T10:00:00Z",
			"supplierDeliveryNote": "DN-1",
			"currencyCode": "EGP",
			"warehouseRef": dict(WAREHOUSE),
			"lines": [
				{
					"lineRef": LINE,
					"erpnextItemRef": dict(ITEM),
					"quantity": "12",
					"unit": "Nos",
					"unitCost": "8.75",
				}
			],
		},
	)


def invoice_wire(basis: str = "receipts") -> dict:
	body = {
		"invoiceRef": INVOICE,
		"basis": basis,
		"supplier": dict(SUPPLIER),
		"supplierInvoiceNumber": "INV-778",
		"dueDate": "2027-01-03",
		"recordedAt": "2026-12-04T09:00:00Z",
		"currencyCode": "EGP",
		"vatApplies": True,
		"supplierTotal": "119.70",
		"lines": [
			{
				"lineRef": LINE,
				"receiptLineRef": LINE if basis == "receipts" else None,
				"erpnextItemRef": dict(ITEM),
				"quantity": "12",
				"unit": "Nos",
				"unitCost": "8.75",
			}
		],
	}
	if basis == "receipts":
		body["againstReceipts"] = [f"goods_receipt:{RECEIPT}"]
	else:
		body["warehouseRef"] = dict(WAREHOUSE)
	return _item("purchase_invoice", f"supplier_invoice:{INVOICE}", "purchaseInvoice", body)


def payment_wire(method: str = "bank_transfer") -> dict:
	return _item(
		"supplier_payment",
		f"supplier_payment:{WORK}",
		"supplierPayment",
		{
			"paymentRef": WORK,
			"supplier": dict(SUPPLIER),
			"method": method,
			"storeId": STORE if method == "cash" else None,
			"reference": "TRX-9",
			"recordedAt": "2026-12-05T09:00:00Z",
			"currencyCode": "EGP",
			"amount": "119.70",
			"allocations": [
				{"invoiceExternalId": f"supplier_invoice:{INVOICE}", "amount": "100.00"},
				{"invoiceExternalId": "supplier_invoice:other", "amount": "19.70"},
			],
		},
	)


def return_wire() -> dict:
	return _item(
		"purchase_return",
		f"supplier_return:{WORK}",
		"purchaseReturn",
		{
			"returnRef": WORK,
			"storeId": STORE,
			"supplier": dict(SUPPLIER),
			"recordedAt": "2026-12-06T09:00:00Z",
			"reason": "damaged",
			"receiptExternalId": f"goods_receipt:{RECEIPT}",
			"invoiceExternalId": None,
			"warehouseRef": dict(WAREHOUSE),
			"lines": [
				{
					"lineRef": LINE,
					"receiptLineRef": LINE,
					"erpnextItemRef": dict(ITEM),
					"quantity": "2",
					"unit": "Nos",
				}
			],
		},
	)


class TestParsing:
	def test_a_receipt_parses_to_its_body_and_no_sale(self):
		item = c.PostingWorkItem.from_wire(receipt_wire())
		assert item.sale is None and item.purchase_invoice is None
		r = item.purchase_receipt
		assert (r.receipt_ref, r.warehouse, r.supplier.name, r.supplier_delivery_note) == (
			RECEIPT,
			"Store 1 - RT",
			"Nile Foods",
			"DN-1",
		)
		assert [(line.item_code, line.quantity, line.unit_cost) for line in r.lines] == [
			("TEA-100", "12", "8.75")
		]

	@pytest.mark.parametrize("basis", ["receipts", "direct"])
	def test_an_invoice_parses_for_either_basis(self, basis):
		inv = c.PostingWorkItem.from_wire(invoice_wire(basis)).purchase_invoice
		assert inv.basis == basis and inv.vat_applies is True and inv.supplier_total == "119.70"
		assert (inv.warehouse is None) == (basis == "receipts")

	@pytest.mark.parametrize("method", ["cash", "bank_transfer"])
	def test_a_payment_parses_with_its_allocations(self, method):
		pay = c.PostingWorkItem.from_wire(payment_wire(method)).supplier_payment
		assert pay.method == method and (pay.store_id is not None) == (method == "cash")
		assert [a.amount for a in pay.allocations] == ["100.00", "19.70"]

	def test_a_return_parses_without_an_invoice(self):
		ret = c.PostingWorkItem.from_wire(return_wire()).purchase_return
		assert ret.invoice_external_id is None and ret.receipt_external_id == f"goods_receipt:{RECEIPT}"

	@pytest.mark.parametrize("make", [receipt_wire, invoice_wire, payment_wire, return_wire])
	def test_parsing_does_not_mutate_its_input(self, make):
		wire = make()
		before = copy.deepcopy(wire)
		c.PostingWorkItem.from_wire(wire)
		assert wire == before


def _body(wire: dict) -> dict:
	(key,) = [
		k for k in ("purchaseReceipt", "purchaseInvoice", "supplierPayment", "purchaseReturn") if k in wire
	]
	return wire[key]


class TestRefusals:
	@pytest.mark.parametrize("make", [receipt_wire, invoice_wire, payment_wire, return_wire])
	def test_an_unknown_key_is_refused_never_dropped(self, make):
		wire = make()
		_body(wire)["vatAmount"] = "14.70"
		with pytest.raises(ValueError, match="forbids"):
			c.PostingWorkItem.from_wire(wire)

	@pytest.mark.parametrize("make", [receipt_wire, invoice_wire, payment_wire, return_wire])
	@pytest.mark.parametrize("foreign", ["sale", "count", "transfer", "purchaseReturn", "purchaseReceipt"])
	def test_a_foreign_body_is_refused(self, make, foreign):
		wire = make()
		if foreign in wire:
			return
		wire[foreign] = {}
		with pytest.raises(ValueError, match="must carry"):
			c.PostingWorkItem.from_wire(wire)

	def test_a_missing_body_is_refused(self):
		wire = receipt_wire()
		del wire["purchaseReceipt"]
		with pytest.raises(ValueError, match="must carry purchaseReceipt"):
			c.PostingWorkItem.from_wire(wire)

	@pytest.mark.parametrize(
		"mutate",
		[
			lambda b: b.pop("againstReceipts"),
			lambda b: b.update(warehouseRef=dict(WAREHOUSE)),
			lambda b: b["lines"][0].update(receiptLineRef=None),
		],
	)
	def test_a_receipts_invoice_must_name_receipts_and_no_warehouse(self, mutate):
		wire = invoice_wire("receipts")
		mutate(_body(wire))
		with pytest.raises(ValueError, match="receipts"):
			c.PostingWorkItem.from_wire(wire)

	@pytest.mark.parametrize(
		"mutate",
		[
			lambda b: b.pop("warehouseRef"),
			lambda b: b.update(againstReceipts=[f"goods_receipt:{RECEIPT}"]),
			lambda b: b["lines"][0].update(receiptLineRef=LINE),
		],
	)
	def test_a_direct_invoice_must_carry_a_warehouse_and_no_receipts(self, mutate):
		wire = invoice_wire("direct")
		mutate(_body(wire))
		with pytest.raises(ValueError, match="direct"):
			c.PostingWorkItem.from_wire(wire)

	@pytest.mark.parametrize("basis", ["credit", None, ""])
	def test_an_unknown_basis_is_refused(self, basis):
		wire = invoice_wire()
		_body(wire)["basis"] = basis
		with pytest.raises(ValueError, match="basis"):
			c.PostingWorkItem.from_wire(wire)

	def test_allocations_that_do_not_sum_to_the_amount_are_refused(self):
		wire = payment_wire()
		_body(wire)["allocations"][1]["amount"] = "19.69"
		with pytest.raises(ValueError, match="sum exactly"):
			c.PostingWorkItem.from_wire(wire)

	def test_a_repeated_invoice_allocation_is_refused(self):
		wire = payment_wire()
		_body(wire)["allocations"][1]["invoiceExternalId"] = f"supplier_invoice:{INVOICE}"
		with pytest.raises(ValueError, match="repeat"):
			c.PostingWorkItem.from_wire(wire)

	@pytest.mark.parametrize(("method", "store"), [("cash", None), ("bank_transfer", STORE)])
	def test_only_a_cash_payment_names_a_store(self, method, store):
		wire = payment_wire(method)
		_body(wire)["storeId"] = store
		with pytest.raises(ValueError, match="storeId"):
			c.PostingWorkItem.from_wire(wire)

	@pytest.mark.parametrize("quantity", ["0", "0.000", "-2", "2.1234567", 2])
	def test_a_quantity_that_is_not_strictly_positive_exact_decimal_is_refused(self, quantity):
		wire = receipt_wire()
		_body(wire)["lines"][0]["quantity"] = quantity
		with pytest.raises(ValueError, match="quantity"):
			c.PostingWorkItem.from_wire(wire)

	@pytest.mark.parametrize("cost", [8.75, "-1", "1.23456"])
	def test_a_float_or_negative_cost_is_refused(self, cost):
		wire = receipt_wire()
		_body(wire)["lines"][0]["unitCost"] = cost
		with pytest.raises(ValueError, match="unitCost"):
			c.PostingWorkItem.from_wire(wire)

	@pytest.mark.parametrize("tax_id", ["12345678", "12345678X", 123456789])
	def test_a_malformed_supplier_tax_id_is_refused(self, tax_id):
		wire = receipt_wire()
		_body(wire)["supplier"]["taxRegistrationNumber"] = tax_id
		with pytest.raises(ValueError, match="taxRegistrationNumber"):
			c.PostingWorkItem.from_wire(wire)

	def test_an_unknown_return_reason_is_refused(self):
		wire = return_wire()
		_body(wire)["reason"] = "changed_mind"
		with pytest.raises(ValueError, match="reason"):
			c.PostingWorkItem.from_wire(wire)


class TestKindsAndHeartbeat:
	def test_the_four_purchase_kinds_are_accepted(self):
		assert {
			"purchase_receipt",
			"purchase_invoice",
			"supplier_payment",
			"purchase_return",
		} <= c.WORK_ITEM_KINDS

	def test_the_heartbeat_advertises_them_now_that_they_post(self):
		# RT-1691: connector-health 1.4.0-draft lists the purchase kinds, and this build posts all four.
		assert not HELD_BACK_KINDS & {
			"purchase_receipt",
			"purchase_invoice",
			"supplier_payment",
			"purchase_return",
		}
		assert {
			"purchase_receipt",
			"purchase_invoice",
			"supplier_payment",
			"purchase_return",
		} <= set(advertised_work_item_kinds())
