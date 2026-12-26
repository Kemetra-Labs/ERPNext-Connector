# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-111 — the ``drawer_cash`` body of posting feed 1.24.0-draft, parsed by ``PostingWorkItem.from_wire``, and the
promise that no site reports the kind yet."""

from __future__ import annotations

import pytest

from retail_tower_erpnext_connector.connector.health.heartbeat import advertised_work_item_kinds
from retail_tower_erpnext_connector.connector.posting import contracts as c
from retail_tower_erpnext_connector.connector.posting.idempotency import key_for

WORK = "0192f0aa-0000-7000-8000-000000000201"
SHIFT = "0192f0aa-0000-7000-8000-000000000202"
MOVEMENT = "0192f0aa-0000-7000-8000-000000000203"
STORE = "0192f0aa-0000-7000-8000-000000000204"


def _wire(external_id: str, body: dict) -> dict:
	return {
		"workItemRef": WORK,
		"kind": "drawer_cash",
		"sourceSystem": "retail-tower",
		"externalId": external_id,
		"payloadHash": "c" * 64,
		"businessDate": "2026-12-24",
		"itemCursor": "c-1",
		"drawerCash": body,
	}


def movement_wire(direction: str = "out", reason: str = "petty_expense", amount: str = "50.00") -> dict:
	return _wire(
		f"drawer_cash:movement:{MOVEMENT}",
		{
			"fact": "movement",
			"shiftRef": SHIFT,
			"movementRef": MOVEMENT,
			"storeId": STORE,
			"direction": direction,
			"reasonCode": reason,
			"amount": amount,
			"currencyCode": "EGP",
			"occurredAt": "2026-12-24T22:30:00.000Z",
		},
	)


def variance_wire(direction: str = "out", amount: str = "7.25") -> dict:
	return _wire(
		f"drawer_cash:variance:{SHIFT}",
		{
			"fact": "variance",
			"shiftRef": SHIFT,
			"storeId": STORE,
			"direction": direction,
			"amount": amount,
			"currencyCode": "EGP",
			"occurredAt": "2026-12-24T22:30:00.000Z",
		},
	)


def test_a_movement_and_a_variance_are_parsed() -> None:
	item = c.PostingWorkItem.from_wire(movement_wire())
	assert item.sale is None and item.drawer_cash is not None
	assert (item.drawer_cash.movement_ref, item.drawer_cash.reason_code) == (MOVEMENT, "petty_expense")
	assert key_for(item) == ("retail-tower", f"drawer_cash:movement:{MOVEMENT}")
	variance = c.PostingWorkItem.from_wire(variance_wire()).drawer_cash
	assert variance is not None
	assert (variance.movement_ref, variance.reason_code, variance.amount) == (None, None, "7.25")


@pytest.mark.parametrize("field", ["movementRef", "reasonCode"])
def test_a_movement_needs_its_reference_and_reason_and_a_variance_may_carry_neither(field: str) -> None:
	wire = movement_wire()
	value = wire["drawerCash"].pop(field)
	with pytest.raises(ValueError, match=field):
		c.PostingWorkItem.from_wire(wire)
	wire = variance_wire()
	wire["drawerCash"][field] = value
	with pytest.raises(ValueError, match="a variance carries no"):
		c.PostingWorkItem.from_wire(wire)


@pytest.mark.parametrize(
	"field, value",
	[
		("fact", "float"),
		("direction", "pay_in"),
		("reasonCode", "over_short"),
		("reasonCode", ["other"]),
		("amount", "0.00"),
		("amount", "-5"),
		("amount", 5),
		("currencyCode", "egp"),
		("occurredAt", "2026-12-24"),
		("shiftRef", "shift-1"),
		("movementRef", MOVEMENT.upper()),
		("storeId", None),
		("note", "for the taxi"),  # the cashier's free text must never arrive here
	],
)
def test_a_malformed_body_is_refused(field: str, value: object) -> None:
	wire = movement_wire()
	wire["drawerCash"][field] = value
	with pytest.raises(ValueError):
		c.PostingWorkItem.from_wire(wire)


@pytest.mark.parametrize(
	"field", ["fact", "shiftRef", "storeId", "direction", "amount", "currencyCode", "occurredAt"]
)
def test_every_required_field_is_required(field: str) -> None:
	wire = movement_wire()
	del wire["drawerCash"][field]
	with pytest.raises((ValueError, KeyError)):
		c.PostingWorkItem.from_wire(wire)


def test_the_body_is_exclusive_to_its_kind() -> None:
	with pytest.raises(ValueError, match="must carry drawerCash"):
		c.PostingWorkItem.from_wire({**movement_wire(), "drawerCash": None})
	with pytest.raises(ValueError, match="must carry openingStock"):
		c.PostingWorkItem.from_wire({**movement_wire(), "kind": "opening_stock"})


def test_only_a_site_with_the_write_identity_reports_the_kind() -> None:
	# RTV-172: connector-health 1.8.0-draft lists it. Backend-Core still emits it only where it is allowed.
	assert "drawer_cash" in c.WORK_ITEM_KINDS
	assert "drawer_cash" not in advertised_work_item_kinds(opening_writer_ready=True)
	assert "drawer_cash" in advertised_work_item_kinds(drawer_cash_writer_ready=True)


@pytest.mark.parametrize("value", [None, 1, "true"])
def test_a_corrected_date_is_a_boolean(value: object) -> None:
	wire = movement_wire()
	wire["drawerCash"]["dateCorrected"] = value
	with pytest.raises(ValueError, match="dateCorrected"):
		c.PostingWorkItem.from_wire(wire)
