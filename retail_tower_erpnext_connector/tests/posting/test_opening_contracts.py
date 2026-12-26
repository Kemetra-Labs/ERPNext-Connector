# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1703 — the two opening bodies of posting feed 1.21.0-draft, parsed by ``PostingWorkItem.from_wire``.

Each body is strict (an unknown key is refused) and exclusive to its kind. Both kinds are parsed and posted but
held back from the heartbeat until the opening write identity lands.
"""

from __future__ import annotations

import pytest

from retail_tower_erpnext_connector.connector.health.heartbeat import (
	HELD_BACK_KINDS,
	OPENING_KINDS,
	advertised_work_item_kinds,
)
from retail_tower_erpnext_connector.connector.posting import contracts as c

WORK = "0192f0aa-0000-7000-8000-000000000101"
BATCH = "0192f0aa-0000-7000-8000-000000000102"
PART = "0192f0aa-0000-7000-8000-000000000103"
STORE = "0192f0aa-0000-7000-8000-000000000104"
CUSTOMER = "0192f0aa-0000-7000-8000-000000000105"
SUPPLIER = "0192f0aa-0000-7000-8000-000000000106"
WAREHOUSE = "Store 1 - RT"
ITEM = "TEA-100"
ACCOUNT = "Capital Stock - RT"


def _item(kind: str, external_id: str, body: str, payload: dict) -> dict:
	return {
		"workItemRef": WORK,
		"kind": kind,
		"sourceSystem": "retail-tower",
		"externalId": external_id,
		"payloadHash": "b" * 64,
		"businessDate": "2027-01-01",
		"itemCursor": "c-1",
		body: payload,
	}


def stock_wire() -> dict:
	return _item(
		"opening_stock",
		f"opening_stock:{PART}",
		"openingStock",
		{
			"batchRef": BATCH,
			"partRef": PART,
			"partIndex": 1,
			"partCount": 1,
			"storeId": STORE,
			"warehouseRef": {"doctype": "Warehouse", "name": WAREHOUSE},
			"currencyCode": "EGP",
			"lines": [
				{
					"lineRef": "L1",
					"erpnextItemRef": {"doctype": "Item", "name": ITEM},
					"quantity": "40",
					"unit": "Nos",
					"valuationRate": "12.50",
				}
			],
		},
	)


def invoice_row(row_ref: str, party_ref: str, amount: str, number: str = "OLD-1") -> dict:
	return {
		"rowRef": row_ref,
		"partyRef": party_ref,
		"partyName": f"Party {row_ref}",
		"legacyInvoiceNumber": number,
		"postingDate": "2026-11-20",
		"dueDate": "2026-12-20",
		"outstandingAmount": amount,
	}


def ledger_wire() -> dict:
	return _item(
		"opening_ledger",
		f"opening_ledger:{BATCH}",
		"openingLedger",
		{
			"batchRef": BATCH,
			"currencyCode": "EGP",
			"stockParts": [f"opening_stock:{PART}"],
			"receivables": [invoice_row("R1", CUSTOMER, "300.00")],
			"payables": [invoice_row("P1", SUPPLIER, "200.00", "BILL-9")],
			"journalLines": [
				{"lineRef": "J1", "accountRef": "Cash - RT", "debit": "1000", "credit": "0"},
				{"lineRef": "J2", "accountRef": ACCOUNT, "debit": "0", "credit": "1600"},
			],
			"accountant": {"name": "A. Accountant", "signedOn": "2026-12-31", "fileSha256": "c" * 64},
		},
	)


def test_opening_stock_parses() -> None:
	item = c.PostingWorkItem.from_wire(stock_wire())
	assert item.kind == "opening_stock" and item.sale is None and item.opening_ledger is None
	body = item.opening_stock
	assert body is not None
	assert (body.warehouse, body.part_index, body.part_count) == (WAREHOUSE, 1, 1)
	assert body.lines[0].item_code == ITEM and body.lines[0].valuation_rate == "12.50"


def test_opening_ledger_parses() -> None:
	body = c.PostingWorkItem.from_wire(ledger_wire()).opening_ledger
	assert body is not None
	assert body.stock_parts == (f"opening_stock:{PART}",)
	assert [r.row_ref for r in body.receivables] == ["R1"]
	assert body.payables[0].legacy_invoice_number == "BILL-9"
	assert [(j.account, j.debit, j.credit) for j in body.journal_lines] == [
		("Cash - RT", "1000", "0"),
		(ACCOUNT, "0", "1600"),
	]
	assert body.accountant.signed_on == "2026-12-31"


@pytest.mark.parametrize(
	"mutate",
	[
		lambda w: w["openingStock"].update(extra=1),
		lambda w: w["openingStock"]["lines"][0].update(extra=1),
		lambda w: w["openingStock"].update(lines=[]),
		lambda w: w["openingStock"]["lines"][0].update(valuationRate="-1"),
		lambda w: w.update(openingLedger=ledger_wire()["openingLedger"]),
		lambda w: w.pop("openingStock"),
	],
	ids=["unknown-key", "unknown-line-key", "no-lines", "negative-rate", "two-bodies", "no-body"],
)
def test_opening_stock_refuses(mutate) -> None:
	wire = stock_wire()
	mutate(wire)
	with pytest.raises((ValueError, KeyError, TypeError)):
		c.PostingWorkItem.from_wire(wire)


def _journal(debit: str, credit: str) -> dict:
	return {"lineRef": "J9", "accountRef": ACCOUNT, "debit": debit, "credit": credit}


@pytest.mark.parametrize(
	"mutate",
	[
		lambda b: b.update(extra=1),
		lambda b: b["journalLines"].append(_journal("5", "5")),
		lambda b: b["journalLines"].append(_journal("0", "0")),
		lambda b: b.update(stockParts=["opening_stock:not-a-uuid"]),
		lambda b: b.update(stockParts=[f"opening_stock:{PART}", f"opening_stock:{PART}"]),
		lambda b: b["accountant"].update(fileSha256="XYZ"),
		lambda b: b["receivables"][0].update(postingDate="2026-13-01"),
		lambda b: b["receivables"][0].update(outstandingAmount="0"),
	],
	ids=[
		"unknown-key",
		"both-sides",
		"neither-side",
		"bad-part-key",
		"duplicate-part",
		"bad-digest",
		"bad-date",
		"zero-amount",
	],
)
def test_opening_ledger_refuses(mutate) -> None:
	wire = ledger_wire()
	mutate(wire["openingLedger"])
	with pytest.raises((ValueError, KeyError, TypeError)):
		c.PostingWorkItem.from_wire(wire)


def test_opening_kinds_are_advertised_only_on_a_site_with_the_opening_write_identity() -> None:
	assert {"opening_stock", "opening_ledger"} == OPENING_KINDS <= set(c.WORK_ITEM_KINDS)
	assert not OPENING_KINDS & set(advertised_work_item_kinds())
	assert not OPENING_KINDS & set(advertised_work_item_kinds(opening_writer_ready=False))
	assert (
		set(advertised_work_item_kinds(opening_writer_ready=True, drawer_cash_writer_ready=True))
		== set(c.WORK_ITEM_KINDS) - HELD_BACK_KINDS
	)
