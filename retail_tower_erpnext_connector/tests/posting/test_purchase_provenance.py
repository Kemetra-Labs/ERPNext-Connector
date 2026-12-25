# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1692 — the purchase documents' provenance plumbing: fields, unique indexes, patch, install hooks (no frappe).

The provenance fields and unique indexes make each purchase kind exactly-once (posting feed 1.18.0-draft), and
the Supplier key keeps one ERPNext Supplier per Retail Tower supplier. They are their own guard set: a site
without them only pauses the four purchase kinds, never sales, counts or transfers.
"""

from __future__ import annotations

import importlib
import json
import sys
import types
from pathlib import Path

import pytest

from retail_tower_erpnext_connector import hooks
from retail_tower_erpnext_connector.connector.posting import compatibility_profile as cp
from retail_tower_erpnext_connector.connector.posting import index_guard as ig

_ROOT = Path(__file__).resolve().parents[2]
_FIXTURE = _ROOT / "fixtures" / "custom_field.json"
_PATCHES_TXT = _ROOT / "patches.txt"
_PATCH = "retail_tower_erpnext_connector.patches.purchase_unique_provenance"
_SCHEMA = "retail_tower_erpnext_connector.connector.schema"

_FIELDS = [
	("Purchase Receipt-rt_source_system", "Purchase Receipt", "rt_source_system", 100, "posting_time"),
	("Purchase Receipt-rt_external_id", "Purchase Receipt", "rt_external_id", 200, "rt_source_system"),
	("Purchase Invoice-rt_source_system", "Purchase Invoice", "rt_source_system", 100, "posting_time"),
	("Purchase Invoice-rt_external_id", "Purchase Invoice", "rt_external_id", 200, "rt_source_system"),
	("Payment Entry-rt_source_system", "Payment Entry", "rt_source_system", 100, "posting_date"),
	("Payment Entry-rt_external_id", "Payment Entry", "rt_external_id", 200, "rt_source_system"),
	("Purchase Receipt Item-rt_line_ref", "Purchase Receipt Item", "rt_line_ref", 140, "item_code"),
	("Purchase Invoice Item-rt_line_ref", "Purchase Invoice Item", "rt_line_ref", 140, "item_code"),
	("Supplier-rt_supplier_ref", "Supplier", "rt_supplier_ref", 36, "supplier_name"),
]


def _fixture() -> dict[str, dict]:
	return {f["name"]: f for f in json.loads(_FIXTURE.read_text(encoding="utf-8"))}


@pytest.fixture
def frappe_standin():
	names = [
		"frappe",
		"frappe.custom",
		"frappe.custom.doctype",
		"frappe.custom.doctype.custom_field",
		"frappe.custom.doctype.custom_field.custom_field",
	]
	saved = {n: sys.modules.get(n) for n in names}
	fake = types.ModuleType("frappe")
	fake.db = types.SimpleNamespace(commit=lambda: None)
	sys.modules["frappe"] = fake
	for n in names[1:-1]:
		sys.modules[n] = types.ModuleType(n)
	leaf = types.ModuleType(names[-1])
	leaf.create_custom_fields = lambda *a, **k: None
	sys.modules[names[-1]] = leaf
	for mod in (_PATCH, _SCHEMA):
		sys.modules.pop(mod, None)
	yield fake
	for n, v in saved.items():
		sys.modules.pop(n, None)
		if v is not None:
			sys.modules[n] = v
	for mod in (_PATCH, _SCHEMA):
		sys.modules.pop(mod, None)


class TestFieldsAndIndexes:
	@pytest.mark.parametrize("name, dt, fieldname, length, after", _FIELDS)
	def test_the_purchase_custom_fields_ship_read_only_and_never_copied(
		self, name, dt, fieldname, length, after
	):
		field = _fixture()[name]
		assert (
			field["dt"],
			field["fieldname"],
			field["fieldtype"],
			field["length"],
			field["insert_after"],
		) == (
			dt,
			fieldname,
			"Data",
			length,
			after,
		)
		assert (field["read_only"], field["no_copy"]) == (1, 1)
		assert "RT-1692" in field["description"] and "Do not edit" in field["description"]

	def test_the_purchase_custom_fields_are_exported_by_hooks_and_named_by_the_profile(self):
		(fixture,) = [f for f in hooks.fixtures if f["dt"] == "Custom Field"]
		(name_filter,) = [f for f in fixture["filters"] if f[0] == "name"]
		assert set(cp.PURCHASE_CUSTOM_FIELDS) == {name for name, *_ in _FIELDS}
		assert set(cp.PURCHASE_CUSTOM_FIELDS) <= set(name_filter[2])

	def test_the_purchase_indexes_are_their_own_guard_and_never_pause_other_kinds(self):
		assert ig.PURCHASE_INDEXES == (
			("Purchase Receipt", "unique_rt_pr_provenance", ("rt_source_system", "rt_external_id")),
			("Purchase Invoice", "unique_rt_pi_provenance", ("rt_source_system", "rt_external_id")),
			("Payment Entry", "unique_rt_pe_provenance", ("rt_source_system", "rt_external_id")),
			("Supplier", "rt_supplier_ref", ("rt_supplier_ref",)),
		)
		for other in (ig.G5_INDEXES, ig.COUNT_INDEXES, ig.TRANSFER_INDEXES):
			assert not set(ig.PURCHASE_INDEXES) & set(other)
		for other in (cp.REQUIRED_CUSTOM_FIELDS, cp.COUNT_CUSTOM_FIELDS, cp.TRANSFER_CUSTOM_FIELDS):
			assert set(cp.PURCHASE_CUSTOM_FIELDS).isdisjoint(other)


class TestPatchAndInstall:
	def test_the_patch_indexes_match_the_guard(self, frappe_standin):
		patch = importlib.import_module(_PATCH)
		assert patch.INDEXES == ig.PURCHASE_INDEXES

	def test_the_patch_owns_the_fields_in_sync_with_the_fixture(self, frappe_standin):
		patch = importlib.import_module(_PATCH)
		fixture = _fixture()
		owned = {
			f"{dt}-{spec['fieldname']}": spec for dt, specs in patch._INDEXED_FIELDS.items() for spec in specs
		}
		assert set(owned) == {name for name, *_ in _FIELDS}
		for name, spec in owned.items():
			shipped = fixture[name]
			for key in (
				"fieldtype",
				"length",
				"insert_after",
				"read_only",
				"no_copy",
				"print_hide",
				"translatable",
			):
				assert spec[key] == shipped[key], (name, key)
			assert spec.get("unique", 0) == shipped.get("unique", 0), (name, "unique")

	def test_the_supplier_ref_is_a_frappe_unique_field_so_schema_sync_keeps_its_index(self, frappe_standin):
		# Frappe's schema sync drops a single-column unique index on a field not marked unique (bench, PR #994).
		patch = importlib.import_module(_PATCH)
		(spec,) = patch._INDEXED_FIELDS["Supplier"]
		assert spec["unique"] == 1 and _fixture()["Supplier-rt_supplier_ref"]["unique"] == 1
		assert ("Supplier", "rt_supplier_ref", ("rt_supplier_ref",)) in patch.INDEXES

	def test_every_indexed_column_is_a_field_the_patch_creates(self, frappe_standin):
		patch = importlib.import_module(_PATCH)
		for doctype, _index, columns in patch.INDEXES:
			created = {spec["fieldname"] for spec in patch._INDEXED_FIELDS[doctype]}
			assert set(columns) <= created, doctype

	def test_the_duplicate_preflight_message_names_the_doctype_and_keys(self, frappe_standin):
		patch = importlib.import_module(_PATCH)
		rows = [{"rt_supplier_ref": "s-1", "n": 2}]
		text = patch.duplicate_message("Supplier", ("rt_supplier_ref",), rows)
		assert "Supplier" in text and "(s-1) x2" in text and "NOT created" in text

	def test_the_patch_is_registered_after_model_sync(self):
		post = _PATCHES_TXT.read_text(encoding="utf-8").split("[post_model_sync]", 1)[1]
		assert "retail_tower_erpnext_connector.patches.purchase_unique_provenance" in post

	@pytest.mark.parametrize("hook", ["after_install", "after_migrate"])
	def test_install_and_every_migrate_ensure_the_purchase_indexes(self, frappe_standin, monkeypatch, hook):
		schema = importlib.import_module(_SCHEMA)
		calls: list[str] = []
		for name in (
			"ensure_g5_indexes",
			"ensure_stock_reconciliation_index",
			"ensure_stock_entry_index",
			"ensure_purchase_indexes",
			"ensure_opening_indexes",
			"ensure_item_product_ref",
			"ensure_give_back_item",
		):
			monkeypatch.setattr(schema, name, lambda n=name: calls.append(n))
		getattr(schema, hook)()
		assert "ensure_purchase_indexes" in calls

	def test_ensure_creates_each_missing_index_once(self, frappe_standin, monkeypatch):
		schema = importlib.import_module(_SCHEMA)
		patch = importlib.import_module(_PATCH)
		ensured: list[tuple] = []
		monkeypatch.setattr(schema, "_ensure", lambda d, i, c, create: ensured.append((d, i, c)))
		schema.ensure_purchase_indexes()
		assert tuple(ensured) == patch.INDEXES
