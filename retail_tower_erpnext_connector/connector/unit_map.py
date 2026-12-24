# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""The unit list a stock report carries (RTV-108; ``stock-view.yaml`` 1.6, ``stock-import.yaml`` 1.2).

It is the SAME operator-kept list the postings use (Connector Settings ``uom_map``, signed decision
``docs/decisions/mapping-uom.md`` Option A), so Backend-Core compares stock with the names the
Connector posts with. It is sent as kept: nothing is normalized or added.

Sent only when the pulled request says ``acceptsUnitMap``: an older Backend-Core's strict body
would refuse it. A request pulled just before a Backend-Core rollback may still be refused; the next
run, or the re-offered import page, then goes without the list.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from .settings_rows import parse_pairs

# The contracts' ``unitMap`` maxItems.
MAX_UNIT_MAP_ENTRIES = 500


@dataclass(frozen=True)
class UnitMapEntry:
	"""``UnitMapEntry`` — one Retail Tower unit and the ERPNext UOM it is posted as."""

	retail_unit: str
	erpnext_uom: str

	def to_wire(self) -> dict[str, object]:
		return {"retailUnit": self.retail_unit, "erpnextUom": self.erpnext_uom}


def parse_uom_map(rows: Iterable | None) -> dict[str, str]:
	"""Child rows ``{dp2_unit, erpnext_uom}`` → ``{unit: uom}``, the list the postings resolve with."""
	return parse_pairs(rows, "dp2_unit", "erpnext_uom", "UOM map")


def build_unit_map(mapping: Mapping[str, str]) -> tuple[UnitMapEntry, ...]:
	"""The list in a stable order; ``ValueError`` when it does not fit the contract."""
	if len(mapping) > MAX_UNIT_MAP_ENTRIES:
		raise ValueError(f"the unit list has {len(mapping)} entries; a report carries {MAX_UNIT_MAP_ENTRIES}")
	return tuple(UnitMapEntry(unit, uom) for unit, uom in sorted(mapping.items()))


def load_unit_map() -> tuple[UnitMapEntry, ...]:
	"""The site's unit list; raises when a row is half-filled or a unit is listed twice."""
	import frappe

	return build_unit_map(parse_uom_map(frappe.get_doc("Connector Settings").uom_map))


def read_unit_map(logger_name: str) -> tuple[UnitMapEntry, ...] | None:
	"""The site's unit list, or ``None`` (with an error log) when it cannot be read.

	For the stock view: a bad row stops the postings but must not stop the report too. Without the
	list Backend-Core compares the names as plain text, and the next run corrects itself. The stock
	import must use :func:`load_unit_map`, because what it records is final.
	"""
	import frappe

	from .text import scrub

	try:
		return load_unit_map()
	except Exception as exc:
		frappe.logger(logger_name).error({"event": "unit_map.unreadable", "detail": scrub(str(exc))})
		return None
