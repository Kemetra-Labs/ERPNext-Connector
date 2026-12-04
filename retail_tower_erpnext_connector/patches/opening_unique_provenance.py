# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""Provenance fields and UNIQUE indexes for the opening documents (RT-1703, W10 RT-1684 slice I-b).

The opening kinds (posting feed 1.21.0-draft: ``opening_stock``, ``opening_ledger``) are exactly-once only while
these indexes exist, as the purchase kinds are (``purchase_unique_provenance``). The opening Stock Reconciliation
uses the count leg's index (``unique_rt_sr_provenance``), an opening Sales Invoice the sale index
(``unique_rt_si_provenance``) and an opening Purchase Invoice the purchase index (``unique_rt_pi_provenance``),
each under its own ``opening_stock:`` / ``opening_ledger:`` key. This patch adds the two that are new:

* Journal Entry: ``(rt_source_system, rt_external_id)``, the batch's opening Journal Entry.
* Customer: ``(rt_customer_ref)``, the Retail Tower customer an opening receivable's ERPNext Customer mirrors. A
  Frappe ``unique`` field, so the index is Frappe's own (named ``rt_customer_ref``) and schema sync keeps it.

Data preflight (fail closed) as in ``purchase_unique_provenance``: a duplicate key makes the patch raise and
create nothing.

Rollback note: DROP ``unique_rt_je_provenance`` (additive); for Customer, clear the field's ``unique`` flag.
"""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from .purchase_unique_provenance import _provenance_fields, duplicate_rows

_PROVENANCE = ("rt_source_system", "rt_external_id")

# (doctype, index name, columns). Kept IN SYNC with index_guard.OPENING_INDEXES and connector.schema.
INDEXES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
	("Journal Entry", "unique_rt_je_provenance", _PROVENANCE),
	("Customer", "rt_customer_ref", ("rt_customer_ref",)),
)

# Kept IN SYNC with fixtures/custom_field.json (the patch owns its prerequisite columns).
_INDEXED_FIELDS = {
	"Journal Entry": _provenance_fields("posting_date"),
	"Customer": [
		{
			"fieldname": "rt_customer_ref",
			"label": "RT Customer Ref",
			"fieldtype": "Data",
			"length": 36,
			"unique": 1,
			"insert_after": "customer_name",
			"read_only": 1,
			"no_copy": 1,
			"print_hide": 1,
			"translatable": 0,
		}
	],
}


def duplicate_message(doctype: str, columns: tuple[str, ...], rows: list[dict]) -> str:
	"""The fail-closed data-preflight error: names the doctype and up to five duplicate keys."""
	sample = ", ".join(
		"(" + ", ".join(str(r.get(c)) for c in columns) + f") x{r.get('n')}" for r in list(rows)[:5]
	)
	return (
		f"opening_unique_provenance: duplicate keys {columns} exist on {doctype} ({len(rows)} key(s); "
		f"first: {sample}); the unique index was NOT created and the opening kinds stay paused. Resolve them "
		"(never edit or cancel a document to hide a mismatch) and re-run migrate."
	)


def execute() -> None:
	create_custom_fields(_INDEXED_FIELDS, ignore_validate=True)
	for doctype, index, columns in INDEXES:
		if not frappe.db.table_exists(doctype):
			continue  # defensive: erpnext should have created it
		present = {c["Field"] for c in frappe.db.sql(f"SHOW COLUMNS FROM `tab{doctype}`", as_dict=True)}
		if not set(columns) <= present:
			raise RuntimeError(
				f"opening_unique_provenance: {doctype} columns {columns} absent after create_custom_fields; "
				"cannot add the opening dedup index; aborting migrate."
			)
		duplicates = duplicate_rows(doctype, columns)
		if duplicates:
			raise RuntimeError(duplicate_message(doctype, columns, duplicates))
		if frappe.db.sql(f"SHOW INDEX FROM `tab{doctype}` WHERE Key_name = %s", (index,)):
			continue  # already present: idempotent
		cols = ", ".join(f"`{c}`" for c in columns)
		frappe.db.sql(f"ALTER TABLE `tab{doctype}` ADD UNIQUE INDEX `{index}` ({cols})")
