# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""Provenance fields and UNIQUE indexes for the purchase documents (RT-1692, W10 I-10c).

The purchase kinds (posting feed 1.18.0-draft: ``purchase_receipt``, ``purchase_invoice``,
``supplier_payment``, ``purchase_return``) are exactly-once only while these indexes exist: a second submit
of an already-posted document (a crash between submit and record, or two workers racing) must fail at the
database. Each index spans Draft, submitted and cancelled documents, so a cancelled document keeps its key and
is never silently re-posted under it.

* Purchase Receipt, Purchase Invoice and Payment Entry: ``(rt_source_system, rt_external_id)``. A purchase
  return is a Purchase Receipt (``is_return``) and its debit note a Purchase Invoice (``is_return``), so they
  share these indexes under their own ``supplier_return:`` keys.
* Supplier: ``(rt_supplier_ref)``, the Retail Tower supplier the ERPNext Supplier mirrors. One Retail Tower
  supplier never maps to two ERPNext Suppliers. The field is a Frappe ``unique`` field, so its index is Frappe's own
  (named ``rt_supplier_ref``) and schema sync keeps it.
* Purchase Receipt Item and Purchase Invoice Item carry ``rt_line_ref`` (no index): the Retail Tower line a
  row belongs to, which an invoice or a return finds its receipt row by.

Data preflight (fail closed): before an index is created, every non-empty key is checked for duplicates. A
duplicate makes the patch raise with the offending keys and create nothing, so an operator resolves them (the
connector never edits or cancels an ERP document to hide a mismatch). The columns are NULL on every document
made by hand, and MariaDB allows many NULLs in a unique index, so those are unaffected.

Rollback note: DROP each index named in ``INDEXES`` (additive); for Supplier, clear the field's ``unique`` flag.
"""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

_PROVENANCE = ("rt_source_system", "rt_external_id")

# (doctype, index name, columns). Kept IN SYNC with index_guard.PURCHASE_INDEXES and connector.schema.
INDEXES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
	("Purchase Receipt", "unique_rt_pr_provenance", _PROVENANCE),
	("Purchase Invoice", "unique_rt_pi_provenance", _PROVENANCE),
	("Payment Entry", "unique_rt_pe_provenance", _PROVENANCE),
	# Frappe's own unique index on a ``unique`` field (named after the field). A single-column unique index on a field
	# that is NOT marked unique is dropped by Frappe's schema sync (``frappe.database.mariadb.schema``), so the
	# field carries ``unique: 1`` and the index is the one Frappe makes and keeps.
	("Supplier", "rt_supplier_ref", ("rt_supplier_ref",)),
)


def _provenance_fields(after: str) -> list[dict]:
	return [
		{
			"fieldname": "rt_source_system",
			"label": "RT Source System",
			"fieldtype": "Data",
			"length": 100,
			"insert_after": after,
			"read_only": 1,
			"no_copy": 1,
			"print_hide": 1,
			"translatable": 0,
		},
		{
			"fieldname": "rt_external_id",
			"label": "RT External Id",
			"fieldtype": "Data",
			"length": 200,
			"insert_after": "rt_source_system",
			"read_only": 1,
			"no_copy": 1,
			"print_hide": 1,
			"translatable": 0,
		},
	]


def _line_ref_field() -> list[dict]:
	return [
		{
			"fieldname": "rt_line_ref",
			"label": "RT Line Ref",
			"fieldtype": "Data",
			"length": 140,
			"insert_after": "item_code",
			"read_only": 1,
			"no_copy": 1,
			"print_hide": 1,
			"translatable": 0,
		}
	]


# Kept IN SYNC with fixtures/custom_field.json. The patch owns its prerequisite columns, because Frappe runs
# patches before fixture sync and a patch that returned early would be recorded as applied.
_INDEXED_FIELDS = {
	"Purchase Receipt": _provenance_fields("posting_time"),
	"Purchase Invoice": _provenance_fields("posting_time"),
	"Payment Entry": _provenance_fields("posting_date"),
	"Purchase Receipt Item": _line_ref_field(),
	"Purchase Invoice Item": _line_ref_field(),
	"Supplier": [
		{
			"fieldname": "rt_supplier_ref",
			"label": "RT Supplier Ref",
			"fieldtype": "Data",
			"length": 36,
			"unique": 1,
			"insert_after": "supplier_name",
			"read_only": 1,
			"no_copy": 1,
			"print_hide": 1,
			"translatable": 0,
		}
	],
}


def duplicate_rows(doctype: str, columns: tuple[str, ...]) -> list[dict]:
	"""Keys held by more than one document of ``doctype`` (any docstatus)."""
	filled = " AND ".join(f"`{c}` IS NOT NULL AND `{c}` != ''" for c in columns)
	cols = ", ".join(f"`{c}`" for c in columns)
	return frappe.db.sql(
		f"SELECT {cols}, COUNT(*) AS n FROM `tab{doctype}` WHERE {filled} GROUP BY {cols} HAVING COUNT(*) > 1",
		as_dict=True,
	)


def duplicate_message(doctype: str, columns: tuple[str, ...], rows: list[dict]) -> str:
	"""The fail-closed data-preflight error: names the doctype and up to five duplicate keys."""
	sample = ", ".join(
		"(" + ", ".join(str(r.get(c)) for c in columns) + f") x{r.get('n')}" for r in list(rows)[:5]
	)
	return (
		f"purchase_unique_provenance: duplicate keys {columns} exist on {doctype} ({len(rows)} key(s); "
		f"first: {sample}); the unique index was NOT created and the purchase kinds stay paused. Resolve them "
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
				f"purchase_unique_provenance: {doctype} columns {columns} absent after create_custom_fields; "
				"cannot add the purchase dedup index; aborting migrate."
			)
		duplicates = duplicate_rows(doctype, columns)
		if duplicates:
			raise RuntimeError(duplicate_message(doctype, columns, duplicates))
		if frappe.db.sql(f"SHOW INDEX FROM `tab{doctype}` WHERE Key_name = %s", (index,)):
			continue  # already present: idempotent
		cols = ", ".join(f"`{c}`" for c in columns)
		frappe.db.sql(f"ALTER TABLE `tab{doctype}` ADD UNIQUE INDEX `{index}` ({cols})")
