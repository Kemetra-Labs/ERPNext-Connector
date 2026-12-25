# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""Frappe glue of item setup (RTV-147): the only place that creates an Item for a product. BENCH-VALIDATION.

FRESH DATA. Every look starts with a commit, which ends the job's transaction: under InnoDB's REPEATABLE READ the next
read opens a new snapshot, so an Item that another worker or a person saved a moment ago is seen.

EACH INSERT STANDS ALONE. It has its own savepoint and is committed before the next line. A refusal leaves nothing
behind. The unique index on ``Item.rt_product_ref`` is what makes a second Item for one product impossible.

Matching is done by the database, which ignores case and accents as ERPNext's own unique keys do. That can only
find more possible matches, never fewer.
"""

from __future__ import annotations

import html
from datetime import UTC, datetime

import frappe

from ..schema import ITEM_PRODUCT_REF as FIELD
from ..schema import index_present
from ..text import scrub
from ..unit_map import parse_uom_map
from . import contracts as c
from .flow import ErpnextBusy, Found, ItemRefused, SiteRules

LOGGER = "retail_tower_item_setup"
_NAME_LENGTH = 140  # of ERPNext's item name
_SAVEPOINT = "rt_item_setup"
_FLAGS = (
	"disabled",
	"is_stock_item",
	"has_variants",
	"is_fixed_asset",
	"has_batch_no",
	"has_serial_no",
	"has_expiry_date",
)
_FACTS = f"name, item_name, stock_uom, {', '.join(_FLAGS)}, {FIELD}"


def utc_now() -> datetime:
	return datetime.now(UTC)


def is_ready() -> bool:
	"""The product reference field and its unique index are on the site."""
	return frappe.get_meta("Item").has_field(FIELD) and index_present("Item", FIELD, (FIELD,))


def read_site() -> SiteRules:
	"""The site's rules for new Items; raises when the unit list is unreadable (a half-filled or repeated row)."""
	units = parse_uom_map(frappe.get_doc("Connector Settings").uom_map)
	existing = frappe.get_all("UOM", filters={"name": ["in", list(units.values())]}, pluck="name")
	group = _item_group()
	return SiteRules(
		units=units,
		erpnext_units={name.casefold(): name for name in existing},
		item_group=group,
		item_group_has_tax=group is not None and _group_has_tax(group),
		batches_enabled=bool(
			int(frappe.db.get_single_value("Stock Settings", "enable_serial_and_batch_no_for_item") or 0)
		),
	)


def _item_group() -> str | None:
	"""The Stock Settings default when it is a leaf, else the first leaf, as for a mirrored Customer."""
	default = frappe.db.get_single_value("Stock Settings", "item_group")
	if default and frappe.db.get_value("Item Group", default, "is_group") == 0:
		return default
	return frappe.db.get_value("Item Group", {"is_group": 0}, "name", order_by="name asc")


def _group_has_tax(group: str) -> bool:
	"""ERPNext copies the group's own tax rows to a new Item and looks in the groups above it at each sale."""
	from frappe.utils.nestedset import get_ancestors_of

	groups = [group, *get_ancestors_of("Item Group", group)]
	return bool(frappe.db.exists("Item Tax", {"parenttype": "Item Group", "parent": ["in", groups]}))


def _facts(row: dict) -> c.ItemFacts:
	return c.ItemFacts(
		row["name"],
		row["item_name"] or "",
		row["stock_uom"],
		*(bool(row[f]) for f in _FLAGS),
		row[FIELD] or None,
	)


def _stored_name(name: str) -> str:
	"""The name as ERPNext will hold it: 140 characters, after Frappe's own cleaning of text that looks like HTML."""
	from frappe.utils.html_utils import sanitize_html

	cut = name[:_NAME_LENGTH].strip()
	while len(stored := sanitize_html(cut) if "<" in cut or ">" in cut else cut) > _NAME_LENGTH:
		cut = cut[:-1]
	return stored


class FrappeItemPort:
	"""``ItemPort`` over the live site."""

	def look(self, line: c.Line) -> Found:
		frappe.db.commit()
		own = frappe.db.sql(
			f"select {_FACTS} from `tabItem` where {FIELD} = %s", (line.product_ref,), as_dict=True
		)
		if own:
			return Found(own=_facts(own[0]))
		return Found(candidates=self._candidates(line))

	def _candidates(self, line: c.Line) -> tuple[c.Candidate, ...]:
		barcode_units: dict[str, str | None] = {}
		if barcodes := line.values(c.BARCODE):
			for parent, unit in frappe.db.sql(
				"select parent, uom from `tabItem Barcode` where parenttype = 'Item' and barcode in %s order by idx",
				(barcodes,),
			):
				barcode_units[parent] = barcode_units.get(parent) or unit
		rows = frappe.db.sql(
			f"""
			select * from (
				select {_FACTS}, name in %(parents)s as by_barcode, name in %(skus)s as by_sku,
					item_name in %(names)s and ifnull({FIELD}, '') = '' as by_name
				from `tabItem`
			) found
			where by_barcode or by_sku or by_name
			order by (by_barcode or by_sku) desc, name limit {c.MAX_CANDIDATES + 1}
			""",
			{
				# No Item has an empty name, so an empty text stands for "none".
				"parents": tuple(barcode_units) or ("",),
				"skus": line.values(c.SKU) or ("",),
				"names": tuple({line.name[:_NAME_LENGTH].strip(), _stored_name(line.name)} - {""}) or ("",),
			},
			as_dict=True,
		)
		return tuple(
			c.Candidate(
				tuple(key for key in c.MATCH_KEYS if row[f"by_{key}"]),
				_facts(row),
				barcode_units.get(row["name"]) if row["by_barcode"] else None,
			)
			for row in rows
		)

	def item_exists(self, item_code: str) -> bool:
		return bool(frappe.db.exists("Item", item_code))

	def create(self, line: c.Line, unit: str, item_group: str) -> None:
		if _group_has_tax(item_group):
			raise ItemRefused(c.ITEM_GROUP_HAS_TAX)  # set after the site was read
		barcodes = line.values(c.BARCODE, tenant_wide_only=True)
		frappe.db.savepoint(_SAVEPOINT)
		try:
			doc = frappe.get_doc(self._document(line, unit, item_group, barcodes))
			# `set_name`: the code is used as sent, also on a site that names Items by a series.
			doc.insert(ignore_permissions=True, set_name=line.item_code)
			self._check_saved(doc, line, unit, barcodes)
			frappe.db.commit()
		except BaseException as exc:
			self._undo()
			raise self._typed(exc, line) from exc

	@staticmethod
	def _document(line: c.Line, unit: str, item_group: str, barcodes: tuple[str, ...]) -> dict:
		"""No tax, price, cost, stock, warehouse or supplier: ERPNext adds the group's own defaults."""
		return {
			"doctype": "Item",
			"item_code": line.item_code,
			"item_name": _stored_name(line.name),
			"description": html.escape(line.name),
			"item_group": item_group,
			"stock_uom": unit,
			"is_stock_item": 1,
			"has_batch_no": int(line.batches),
			"has_expiry_date": int(line.expiry),
			"create_new_batch": 0,
			"has_serial_no": 0,
			"barcodes": [{"barcode": barcode} for barcode in barcodes],
			FIELD: line.product_ref,
		}

	@staticmethod
	def _check_saved(doc, line: c.Line, unit: str, barcodes: tuple[str, ...]) -> None:
		"""What ERPNext or another app on the site may have changed on the way."""
		if doc.taxes:
			raise ItemRefused(c.ITEM_GROUP_HAS_TAX)
		if tuple(row.barcode for row in doc.barcodes) != barcodes:
			raise ItemRefused(c.BARCODE_NOT_ACCEPTED)
		if (doc.name, doc.stock_uom, doc.get(FIELD)) != (line.item_code, unit, line.product_ref):
			raise ItemRefused(c.REFUSED_BY_ERPNEXT)

	@staticmethod
	def _undo() -> None:
		try:
			frappe.db.rollback(save_point=_SAVEPOINT)
		except Exception:
			frappe.db.rollback()  # a deadlock victim loses the savepoint with its transaction

	@staticmethod
	def _typed(exc: BaseException, line: c.Line) -> BaseException:
		"""ERPNext's error in the words of the flow. A uniqueness error may be a race; the flow looks again."""
		busy = (
			frappe.QueryDeadlockError,
			frappe.QueryTimeoutError,
			frappe.TimestampMismatchError,
			frappe.db.OperationalError,
			frappe.db.InterfaceError,
		)
		if not isinstance(exc, Exception) or isinstance(exc, ItemRefused):
			return exc
		if isinstance(exc, busy):
			return ErpnextBusy(f"{type(exc).__name__}: {exc}")
		frappe.logger(LOGGER).error(
			{
				"event": "item_setup.item.refused",
				"product_ref": line.product_ref,
				"error": type(exc).__name__,
				"detail": scrub(str(exc), 500),
			}
		)
		return ItemRefused(_refusal_reason(exc))


def _refusal_reason(exc: Exception) -> str:
	if type(exc).__name__ == "InvalidBarcode":
		return c.BARCODE_NOT_ACCEPTED
	if isinstance(exc, frappe.UniqueValidationError | frappe.DuplicateEntryError):
		doctype = exc.args[0] if exc.args else None  # Frappe raises both with the doctype first
		if doctype == "Item Barcode":
			return c.BARCODE_NOT_ACCEPTED
		if doctype == "Item" and isinstance(exc, frappe.DuplicateEntryError):
			return c.ITEM_CODE_TAKEN
	return c.REFUSED_BY_ERPNEXT
