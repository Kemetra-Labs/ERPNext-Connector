# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt
"""RTV-111 — the glue routes ``drawer_cash`` to its own leg with the Mode of Payment mapped to ``cash`` (no bench)."""

import sys
import types

import pytest

from retail_tower_erpnext_connector.connector.posting import contracts as c
from retail_tower_erpnext_connector.connector.posting import drawer_cash_flow
from retail_tower_erpnext_connector.connector.posting.tender import TenderModeMap
from retail_tower_erpnext_connector.connector.posting.uom import (
	PreResolvedWarehouse,
	StoreCustomerMap,
	UomMap,
)

from . import test_concurrency_conflict_glue as harness
from .test_drawer_cash_contracts import movement_wire

load_glue = harness.load_glue  # the harness's fixture, re-exported by name
_PORT = "retail_tower_erpnext_connector.connector.posting.frappe_drawer_cash_port"


@pytest.mark.parametrize(
	"tenders, cash_mode", [({"cash": "Cash"}, "Cash"), ({"card_external": "Card"}, None)]
)
def test_a_drawer_cash_item_is_routed_to_its_leg(load_glue, monkeypatch, tenders, cash_mode):
	world = harness._World()
	glue = load_glue(harness._Frappe(world))
	port_module = types.ModuleType(_PORT)
	port_module.FrappeDrawerCashPort = lambda mode: ("port", mode)
	monkeypatch.setitem(sys.modules, _PORT, port_module)
	routed = []
	monkeypatch.setattr(
		drawer_cash_flow,
		"post_drawer_cash_work_item",
		lambda item, *, client, store, port: routed.append((item.kind, port)) or "posted",
	)
	outcome = glue.post_work_item(
		c.PostingWorkItem.from_wire(movement_wire()),
		client=harness._Client(world),
		store=harness._Store(world),
		uom_map=UomMap({"each": "Nos"}),
		warehouses=PreResolvedWarehouse({}),
		customers=StoreCustomerMap({}),
		tenders=TenderModeMap(tenders),
		correlation_id="rtv111-test",
	)
	assert (outcome, routed) == ("posted", [("drawer_cash", ("port", cash_mode))])
	assert world.acks == [] and world.records == []  # the leg acks; the sale replay guard is not consulted
