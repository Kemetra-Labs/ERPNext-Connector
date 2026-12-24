# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""Reading a two-column Connector Settings child table, fail loud (frappe-free).

Shared by the posting settings (:mod:`.posting.config`) and the unit list the stock reports carry
(:mod:`.unit_map`). Moved out of ``posting.config`` for RTV-108; behaviour unchanged.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping


class ConfigError(Exception):
	"""A Connector Settings row is malformed (blank field or duplicate key) — fail loud."""


def _row_get(row: object, field: str) -> str:
	"""Read ``field`` from a child-table row (dict-like or attr-like), as a stripped string."""
	if isinstance(row, Mapping):
		value = row.get(field)
	else:  # a Frappe Document row exposes fields as attributes
		value = getattr(row, field, None)
	return "" if value is None else str(value).strip()


def parse_pairs(rows: Iterable | None, key_field: str, value_field: str, label: str) -> dict[str, str]:
	"""Parse child rows into a ``{key: value}`` dict; raise on a blank field or duplicate key."""
	out: dict[str, str] = {}
	for row in rows or []:
		key = _row_get(row, key_field)
		value = _row_get(row, value_field)
		if not key or not value:
			raise ConfigError(
				f"{label} row is incomplete: {key_field}={key!r}, {value_field}={value!r} "
				"(both are required — fix the Connector Settings row, do not leave it half-filled)"
			)
		if key in out:
			raise ConfigError(
				f"{label} has a duplicate {key_field}={key!r} — ambiguous mapping "
				"(remove the duplicate row; the connector never silently picks last-wins)"
			)
		out[key] = value
	return out
