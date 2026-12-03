# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt
"""RT-1692 — the glue routes every purchase kind to the purchase legs (no bench).

Each leg (``purchase_posting``) does its own Draft-aware provenance lookup and acks its own outcome, so the glue
neither consults the sale replay guard nor acks anything itself. The heartbeat still holds the purchase kinds back
until Backend-Core emits them.

The harness is the RT-1351 one (``test_concurrency_conflict_glue``).
"""

import pytest

from retail_tower_erpnext_connector.connector.posting import contracts as c
from retail_tower_erpnext_connector.connector.posting.tender import TenderModeMap
from retail_tower_erpnext_connector.connector.posting.uom import (
	PreResolvedWarehouse,
	StoreCustomerMap,
	UomMap,
)

from . import test_concurrency_conflict_glue as harness
from . import test_purchase_contracts as wires

load_glue = harness.load_glue  # the harness's fixture, re-exported by name


@pytest.mark.parametrize(
	"make", [wires.receipt_wire, wires.invoice_wire, wires.payment_wire, wires.return_wire]
)
def test_every_purchase_kind_is_routed_to_the_purchase_legs(load_glue, monkeypatch, make):
	world = harness._World()
	glue = load_glue(harness._Frappe(world))
	item = c.PostingWorkItem.from_wire(make())
	routed = []
	monkeypatch.setattr(glue, "_post_purchase", lambda wi, **kw: routed.append(wi.kind) or "posted")

	outcome = glue.post_work_item(
		item,
		client=harness._Client(world),
		store=harness._Store(world),
		uom_map=UomMap({"each": "Nos"}),
		warehouses=PreResolvedWarehouse({}),
		customers=StoreCustomerMap({}),
		tenders=TenderModeMap({}),
		correlation_id="rt1692-test",
	)

	assert (outcome, routed) == ("posted", [item.kind])
	assert world.acks == [] and world.records == []  # the leg acks; the sale replay guard is not consulted
