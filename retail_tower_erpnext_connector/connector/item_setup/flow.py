# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""What happens to one line of an item setup request (RTV-147). Pure: ERPNext is behind a port.

For each product: the Item that carries its reference, else the Items that may be it, else the reason why none can be
created, and only then, when Backend-Core asked to create, a new Item. The look comes right before the insert, on fresh
data, and is repeated after a refusal: whatever exists by then is reported before any problem.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol

from . import contracts as c

# ERPNext's own length of a barcode.
MAX_BARCODE = 140
# So many lines in a row that broke for an unknown reason mean that ERPNext itself is in trouble.
_MAX_BROKEN = 3


@dataclass(frozen=True)
class SiteRules:
	"""What the site's settings say about new Items, read once for a request."""

	units: Mapping[str, str]  # the signed list: a Retail Tower unit name to the ERPNext unit it is kept with
	erpnext_units: Mapping[str, str]  # those ERPNext units that exist: casefolded name to name
	item_group: str | None
	item_group_has_tax: bool
	batches_enabled: bool


@dataclass(frozen=True)
class Found:
	own: c.ItemFacts | None = None
	candidates: tuple[
		c.Candidate, ...
	] = ()  # those found by barcode or SKU first; one more than allowed at most


class ItemRefused(Exception):
	"""ERPNext did not take the new Item; nothing of it is left behind."""

	def __init__(self, reason: str) -> None:
		super().__init__(reason)
		self.reason = reason


class ErpnextBusy(Exception):
	"""A lock, a deadlock or a lost connection: nothing is known to be wrong with the product."""


class ItemPort(Protocol):
	def look(self, line: c.Line) -> Found:
		"""What ERPNext holds now, on fresh data. Writes nothing."""
		...

	def item_exists(self, item_code: str) -> bool: ...

	def create(self, line: c.Line, unit: str, item_group: str) -> None:
		"""Insert and save one Item, or raise :class:`ItemRefused` or :class:`ErpnextBusy`."""
		...


def erpnext_unit(unit: c.LineUnit, site: SiteRules) -> str:
	"""The ERPNext unit of a line, never guessed; :class:`ItemRefused` when it is not listed or not clear."""
	names = [site.units[name] for name in (unit.name, *unit.same_as) if name in site.units]
	if unit.name not in site.units or names[0].casefold() not in site.erpnext_units:
		raise ItemRefused(c.UNIT_NOT_LISTED)
	if len({name.casefold() for name in names}) > 1:
		raise ItemRefused(c.UNIT_AMBIGUOUS)
	return site.erpnext_units[names[0].casefold()]


def check_site(line: c.Line, site: SiteRules) -> str | None:
	"""Everything that can be known to stand in the way without inserting. Returns the ERPNext unit, or ``None`` when
	the product's unit is not recorded yet."""
	unit = None if line.unit is None else erpnext_unit(line.unit, site)
	if site.item_group is None:
		raise ItemRefused(c.NO_ITEM_GROUP)
	if site.item_group_has_tax:
		raise ItemRefused(c.ITEM_GROUP_HAS_TAX)
	if line.batches and not site.batches_enabled:
		raise ItemRefused(c.BATCHES_NOT_ENABLED)
	barcodes = line.values(c.BARCODE, tenant_wide_only=True)
	# ERPNext's barcodes are unique without regard to case, also within one Item.
	if any(len(b) > MAX_BARCODE for b in barcodes) or len({b.casefold() for b in barcodes}) < len(barcodes):
		raise ItemRefused(c.BARCODE_NOT_ACCEPTED)
	return unit


def run_line(port: ItemPort, line: c.Line, site: SiteRules, kind: str) -> dict:
	"""The contract's result for one line."""
	if existing := _existing(port, line):
		return existing
	created = False
	try:
		unit = check_site(line, site)
		if kind == c.LOOK:
			return c.none_found(line)
		if port.item_exists(line.item_code):
			raise ItemRefused(c.ITEM_CODE_TAKEN)
		port.create(line, unit, site.item_group)
		created = True
	except ItemRefused as refusal:
		# Another worker or a person may have been faster: what exists is told before the problem.
		return _existing(port, line) or c.held(line, refusal.reason)
	except ErpnextBusy:
		# Usually the other worker's insert of the same Item, which is there by now.
		if existing := _existing(port, line):
			return existing
		raise
	return _existing(port, line, created_now=created) or c.not_reached(line)


def _existing(port: ItemPort, line: c.Line, *, created_now: bool = False) -> dict | None:
	found = port.look(line)
	if found.own is not None:
		return c.own_item(line, found.own, created_now=created_now)
	return c.candidates(line, found.candidates) if found.candidates else None


def run_lines(
	port: ItemPort,
	request: c.ItemSetupRequest,
	site: SiteRules,
	*,
	time_is_up: Callable[[], bool],
	broken: Callable[[c.Line, Exception], None],
) -> list[dict]:
	"""One result for every line, in order. ``broken`` is told about a line that ended for an unknown reason; it is
	reported as not reached, and so is the rest after a few of them in a row."""
	results = []
	in_a_row = 0
	for line in request.lines:
		if in_a_row >= _MAX_BROKEN or time_is_up():
			results.append(c.not_reached(line))
			continue
		try:
			results.append(run_line(port, line, site, request.kind))
			in_a_row = 0
		except Exception as exc:
			in_a_row += 1
			broken(line, exc)
			results.append(c.not_reached(line))
	return results
