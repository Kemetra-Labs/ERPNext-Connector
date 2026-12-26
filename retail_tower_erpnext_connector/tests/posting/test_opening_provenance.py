# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1703 — the opening documents' provenance plumbing: fields, unique indexes, patch, install hooks (no frappe).

The opening legs reuse the Stock Reconciliation, Sales Invoice, Purchase Invoice and Supplier indexes and add two:
the Journal Entry provenance and the Customer mirror key. A site without them pauses only the opening kinds.
"""

from __future__ import annotations

import importlib
import json
from pathlib import Path

import pytest

from retail_tower_erpnext_connector import hooks
from retail_tower_erpnext_connector.connector.posting import compatibility_profile as cp
from retail_tower_erpnext_connector.connector.posting import index_guard as ig

from .test_purchase_provenance import frappe_standin  # noqa: F401 (the shared frappe stand-in fixture)

_ROOT = Path(__file__).resolve().parents[2]
_FIXTURE = _ROOT / "fixtures" / "custom_field.json"
_PATCHES_TXT = _ROOT / "patches.txt"
_PATCH = "retail_tower_erpnext_connector.patches.opening_unique_provenance"
_SCHEMA = "retail_tower_erpnext_connector.connector.schema"
_NAMES = {
	"Journal Entry-rt_source_system",
	"Journal Entry-rt_external_id",
	"Customer-rt_customer_ref",
	"Purchase Invoice-rt_invoice_external_id",
}


def _fixture() -> dict[str, dict]:
	return {f["name"]: f for f in json.loads(_FIXTURE.read_text(encoding="utf-8"))}


def test_the_fields_ship_read_only_never_copied_and_exported() -> None:
	fixture = _fixture()
	for name in _NAMES:
		field = fixture[name]
		assert (field["fieldtype"], field["read_only"], field["no_copy"]) == ("Data", 1, 1), name
		assert "RT-1703" in field["description"] or "RTV-127" in field["description"], name
	assert fixture["Customer-rt_customer_ref"]["unique"] == 1
	(custom,) = [f for f in hooks.fixtures if f["dt"] == "Custom Field"]
	(name_filter,) = [f for f in custom["filters"] if f[0] == "name"]
	assert set(cp.OPENING_CUSTOM_FIELDS) == _NAMES and _NAMES <= set(name_filter[2])


def test_the_opening_guard_covers_every_document_the_legs_write() -> None:
	doctypes = {doctype for doctype, _, _ in ig.OPENING_INDEXES}
	assert doctypes == {
		"Stock Reconciliation",
		"Sales Invoice",
		"Purchase Invoice",
		"Journal Entry",
		"Customer",
		"Supplier",
	}
	assert "Posting Log" not in doctypes  # the sales replay table never pauses the opening kinds


def test_the_patch_indexes_are_in_the_guard_and_own_their_fields(frappe_standin) -> None:  # noqa: F811
	patch = importlib.import_module(_PATCH)
	assert set(patch.INDEXES) <= set(ig.OPENING_INDEXES)
	fixture = _fixture()
	for doctype, _index, columns in patch.INDEXES:
		specs = {spec["fieldname"]: spec for spec in patch._INDEXED_FIELDS[doctype]}
		assert set(columns) <= set(specs), doctype
		for fieldname, spec in specs.items():
			shipped = fixture[f"{doctype}-{fieldname}"]
			for key in ("fieldtype", "length", "insert_after", "read_only", "no_copy"):
				assert spec[key] == shipped[key], (doctype, fieldname, key)
			assert spec.get("unique", 0) == shipped.get("unique", 0)


def test_the_patch_is_registered_after_model_sync() -> None:
	post = _PATCHES_TXT.read_text(encoding="utf-8").split("[post_model_sync]", 1)[1]
	assert "retail_tower_erpnext_connector.patches.opening_unique_provenance" in post


@pytest.mark.parametrize("hook", ["after_install", "after_migrate"])
def test_install_and_every_migrate_ensure_the_opening_indexes(frappe_standin, monkeypatch, hook) -> None:  # noqa: F811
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
	assert "ensure_opening_indexes" in calls


def test_ensure_creates_each_missing_index_once(frappe_standin, monkeypatch) -> None:  # noqa: F811
	schema = importlib.import_module(_SCHEMA)
	patch = importlib.import_module(_PATCH)
	ensured: list[tuple] = []
	monkeypatch.setattr(schema, "_ensure", lambda d, i, c, create: ensured.append((d, i, c)))
	schema.ensure_opening_indexes()
	assert tuple(ensured) == patch.INDEXES
