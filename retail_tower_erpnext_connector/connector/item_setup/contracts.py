# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""Wire shapes of Backend-Core's item setup feed (``item-setup-feed.yaml`` 1.0.0-draft, RTV-147).

Class names are the contract's schema names. The request is parsed tolerantly (an additive field never stops it);
what the Connector sends is built here, exactly as the strict report schema wants it. NO frappe.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

LOOK = "look"
CREATE = "create"

NOT_READY = "not_ready"
READ_FAILED = "read_failed"

UNIT_NOT_LISTED = "unit_not_listed"
UNIT_AMBIGUOUS = "unit_ambiguous"
NO_ITEM_GROUP = "no_item_group"
ITEM_GROUP_HAS_TAX = "item_group_has_tax"
BATCHES_NOT_ENABLED = "batches_not_enabled"
BARCODE_NOT_ACCEPTED = "barcode_not_accepted"
ITEM_CODE_TAKEN = "item_code_taken"
REFUSED_BY_ERPNEXT = "refused_by_erpnext"

# Spelled out, so that the contracts check can compare them with the contract.
FAILURE_CODES = frozenset({"not_ready", "read_failed"})
HELD_REASONS = frozenset(
	{
		"unit_not_listed",
		"unit_ambiguous",
		"no_item_group",
		"item_group_has_tax",
		"batches_not_enabled",
		"barcode_not_accepted",
		"item_code_taken",
		"refused_by_erpnext",
	}
)

BARCODE = "barcode"
SKU = "sku"
NAME = "name"
MATCH_KEYS = (BARCODE, SKU, NAME)
MAX_CANDIDATES = 10

_TRACKING_MODES = frozenset({"none", "batch"})
# The contract's own pattern, as one literal so that the contracts check can compare the two.
_ITEM_CODE = re.compile(r"^RT-[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}(-([2-9]|[1-9][0-9]))?\Z")


def _text(wire: Mapping[str, object], key: str) -> str:
	value = wire[key]
	if not isinstance(value, str) or not value:
		raise ValueError(f"item setup: {key} must be a non-empty string")
	return value


def _flag(wire: Mapping[str, object], key: str) -> bool:
	value = wire[key]
	if not isinstance(value, bool):
		raise ValueError(f"item setup: {key} must be true or false")
	return value


def _list(wire: Mapping[str, object], key: str) -> list:
	value = wire[key]
	if not isinstance(value, list):
		raise ValueError(f"item setup: {key} must be a list")
	return value


@dataclass(frozen=True)
class Identifier:
	type: str
	value: str
	tenant_wide: bool

	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> Identifier:
		kind = _text(wire, "type")
		if kind not in (BARCODE, SKU):
			raise ValueError(f"item setup: unknown identifier type {kind!r}")
		return cls(kind, _text(wire, "value"), _flag(wire, "tenantWide"))


@dataclass(frozen=True)
class LineUnit:
	name: str
	same_as: tuple[str, ...] = ()

	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> LineUnit:
		names = _list(wire, "sameAs")
		if any(not isinstance(name, str) for name in names):
			raise ValueError("item setup: sameAs must hold strings")
		return cls(_text(wire, "name"), tuple(names))


@dataclass(frozen=True)
class Line:
	"""One product: a :class:`LookLine` or a :class:`CreateLine`."""

	product_ref: str
	name: str
	identifiers: tuple[Identifier, ...]
	batches: bool
	expiry: bool
	unit: LineUnit | None = None
	item_code: str | None = None  # only to create

	def values(self, kind: str, *, tenant_wide_only: bool = False) -> tuple[str, ...]:
		"""The product's barcodes or SKUs, each value once."""
		return tuple(
			dict.fromkeys(
				i.value
				for i in self.identifiers
				if i.type == kind and (i.tenant_wide or not tenant_wide_only)
			)
		)


def _product(wire: Mapping[str, object]) -> dict:
	"""What the two kinds of line share."""
	tracking = _text(wire, "trackingMode")
	if tracking not in _TRACKING_MODES:
		raise ValueError(f"item setup: unknown trackingMode {tracking!r}")
	batches = tracking == "batch"
	return {
		"product_ref": _text(wire, "productRef"),
		"name": _text(wire, "name"),
		"identifiers": tuple(Identifier.from_wire(i) for i in _list(wire, "identifiers")),
		"batches": batches,
		"expiry": batches and _flag(wire, "expiryRequired"),
	}


class LookLine(Line):
	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> LookLine:
		unit = wire.get("unit")
		return cls(**_product(wire), unit=None if unit is None else LineUnit.from_wire(unit))


class CreateLine(Line):
	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> CreateLine:
		code = _text(wire, "itemCode")
		if not _ITEM_CODE.fullmatch(code):
			raise ValueError(f"item setup: {code!r} is not a Retail Tower item code")
		return cls(**_product(wire), unit=LineUnit.from_wire(wire["unit"]), item_code=code)


@dataclass(frozen=True)
class ItemSetupRequest:
	"""The one open request of the tenant: a :class:`LookRequest` or a :class:`CreateRequest`."""

	kind: str
	request_ref: str
	expires_at: datetime
	lines: tuple[Line, ...]


def _header(wire: Mapping[str, object]) -> dict:
	"""What the two kinds of request share."""
	expires_at = datetime.fromisoformat(_text(wire, "expiresAt"))
	if expires_at.tzinfo is None:
		raise ValueError("item setup: expiresAt has no time zone")
	if not _list(wire, "lines"):
		raise ValueError("item setup: a request needs a line")
	return {"kind": _text(wire, "kind"), "request_ref": _text(wire, "requestRef"), "expires_at": expires_at}


class LookRequest(ItemSetupRequest):
	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> LookRequest:
		return cls(**_header(wire), lines=tuple(LookLine.from_wire(line) for line in wire["lines"]))


class CreateRequest(ItemSetupRequest):
	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> CreateRequest:
		return cls(**_header(wire), lines=tuple(CreateLine.from_wire(line) for line in wire["lines"]))


def parse_request(wire: Mapping[str, object]) -> ItemSetupRequest:
	"""``ItemSetupRequest`` of the contract, selected by ``kind``."""
	kind = _text(wire, "kind")
	if kind == LOOK:
		return LookRequest.from_wire(wire)
	if kind == CREATE:
		return CreateRequest.from_wire(wire)
	raise ValueError(f"item setup: unknown request kind {kind!r}")


@dataclass(frozen=True)
class ItemFacts:
	"""What ERPNext holds about one Item. No price, cost, quantity or account."""

	item_code: str
	item_name: str
	stock_unit: str
	disabled: bool
	is_stock_item: bool
	is_template: bool
	is_fixed_asset: bool
	has_batch_no: bool
	has_serial_no: bool
	has_expiry_date: bool
	item_product_ref: str | None

	def to_wire(self) -> dict:
		return {
			"itemCode": self.item_code,
			"itemName": self.item_name,
			"stockUnit": self.stock_unit,
			"disabled": self.disabled,
			"isStockItem": self.is_stock_item,
			"isTemplate": self.is_template,
			"isFixedAsset": self.is_fixed_asset,
			"hasBatchNo": self.has_batch_no,
			"hasSerialNo": self.has_serial_no,
			"hasExpiryDate": self.has_expiry_date,
			"itemProductRef": self.item_product_ref,
		}


@dataclass(frozen=True)
class Candidate:
	matched_by: tuple[str, ...]
	item: ItemFacts
	barcode_unit: str | None = None

	def to_wire(self) -> dict:
		wire: dict = {"matchedBy": list(self.matched_by), "item": self.item.to_wire()}
		if self.barcode_unit:
			wire["barcodeUnit"] = self.barcode_unit
		return wire


def own_item(line: Line, item: ItemFacts, *, created_now: bool) -> dict:
	return {
		"productRef": line.product_ref,
		"result": "own_item",
		"createdNow": created_now,
		"item": item.to_wire(),
	}


def candidates(line: Line, found: tuple[Candidate, ...]) -> dict:
	return {
		"productRef": line.product_ref,
		"result": "candidates",
		"candidates": [c.to_wire() for c in found[:MAX_CANDIDATES]],
		"more": len(found) > MAX_CANDIDATES,
	}


def held(line: Line, reason: str) -> dict:
	if reason not in HELD_REASONS:
		raise ValueError(f"item setup: unknown reason {reason!r}")
	return {"productRef": line.product_ref, "result": "held", "reason": reason}


def none_found(line: Line) -> dict:
	return {"productRef": line.product_ref, "result": "none"}


def not_reached(line: Line) -> dict:
	return {"productRef": line.product_ref, "result": "not_reached"}


def completed_report(lines: list[dict], observed_at: str) -> dict:
	return {"outcome": "completed", "observedAt": observed_at, "lines": lines}


def failed_report(code: str, observed_at: str) -> dict:
	if code not in FAILURE_CODES:
		raise ValueError(f"item setup: unknown failure code {code!r}")
	return {"outcome": "failed", "failureCode": code, "observedAt": observed_at}
