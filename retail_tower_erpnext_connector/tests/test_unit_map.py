# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-108 — the unit list a stock report carries is the list the postings use, sent as kept."""

import sys
import types

import pytest

from retail_tower_erpnext_connector.connector import unit_map as u
from retail_tower_erpnext_connector.connector.posting.config import parse_uom_map


def test_it_is_the_postings_own_parser():
	assert u.parse_uom_map is parse_uom_map


def test_the_list_is_sorted_and_the_names_are_untouched():
	built = u.build_unit_map({"unit": "Nos", "Each ": "Nos", "each": "Nos"})
	assert [e.to_wire() for e in built] == [
		{"retailUnit": "Each ", "erpnextUom": "Nos"},
		{"retailUnit": "each", "erpnextUom": "Nos"},
		{"retailUnit": "unit", "erpnextUom": "Nos"},
	]


def test_an_empty_list_is_a_list():
	assert u.build_unit_map({}) == ()


def test_more_entries_than_the_contract_takes_are_refused():
	with pytest.raises(ValueError):
		u.build_unit_map({f"u{i}": "Nos" for i in range(u.MAX_UNIT_MAP_ENTRIES + 1)})


def _site(monkeypatch, rows):
	errors = []
	fake = types.ModuleType("frappe")
	fake.get_doc = lambda name: types.SimpleNamespace(uom_map=rows)
	fake.logger = lambda _name: types.SimpleNamespace(error=errors.append)
	monkeypatch.setitem(sys.modules, "frappe", fake)
	return errors


def test_read_unit_map_reads_connector_settings(monkeypatch):
	errors = _site(monkeypatch, [{"dp2_unit": "each", "erpnext_uom": "Nos"}])
	assert u.read_unit_map("x") == (u.UnitMapEntry("each", "Nos"),)
	assert errors == []


@pytest.mark.parametrize(
	"rows",
	[
		[{"dp2_unit": "each", "erpnext_uom": ""}],
		[{"dp2_unit": "each", "erpnext_uom": "Nos"}, {"dp2_unit": "each", "erpnext_uom": "Box"}],
	],
)
def test_a_list_that_cannot_be_read_is_logged_and_left_out(monkeypatch, rows):
	errors = _site(monkeypatch, rows)
	assert u.read_unit_map("x") is None
	assert [e["event"] for e in errors] == ["unit_map.unreadable"]
