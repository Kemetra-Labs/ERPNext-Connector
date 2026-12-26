# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""Frozen read-models for the fixed 012 posting-feed contract (T010).

These mirror Data-Pulse-2's ``posting-feed.yaml`` 1:1 (1.30.0-draft, including the RTV-170 payment methods, the RTV-32 write-off body, the RTV-111 drawer cash body, the RT-1703 opening bodies, the RT-1692 purchase bodies, the RT-76 feed-1.2
``Sale.tenders`` settlement field, the RT-450 tracked-line fields and the RT-1114 ``voucher``
tender method with its ``redemptionId``). The contract is
DP2-owned and read-only (FR-015, Principle I) — these DTOs CITE it, never re-derive it.

Apply-only invariant (rider R2 / Q-CON-004): every offered ``SaleLine`` carries a
DP2-resolved ``erpnextItemRef``. A line missing it is an upstream contract violation —
parsing raises :class:`MissingErpnextItemRef` (the connector never resolves/guesses; FR-001).

This module imports NO frappe — it is the pure-Python core and is unit-tested locally.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

# 012 RejectionReason.category — the closed set. No new wire reason is ever invented
# (FR-007). An unmapped unit is a `validation` failure (there is no `unmapped_uom`).
REJECTION_CATEGORIES: frozenset[str] = frozenset(
	{"validation", "closed_period", "unmapped_item", "unmapped_account", "other"}
)

# 012 OutcomeAckRequest.outcome enum.
OUTCOMES: frozenset[str] = frozenset(
	{"posted", "failed_transient", "permanently_rejected", "reconciliation_required", "verified_noop"}
)

# 012 PostingWorkItem.kind enum.
WORK_ITEM_KINDS: frozenset[str] = frozenset(
	{
		"sale_post",
		"reversal",
		"inventory_count",
		"transfer_dispatch",
		"transfer_receive",
		# RT-1692 (posting feed 1.19.0-draft), posted since RT-1692 and advertised in the heartbeat since
		# connector-health 1.4.0-draft (RT-1691).
		"purchase_receipt",
		"purchase_invoice",
		"supplier_payment",
		"purchase_return",
		# RT-1703 (posting feed 1.21.0-draft): parsed and posted here; NOT advertised in the heartbeat until the
		# opening write identity lands, so Backend-Core does not emit them yet.
		"opening_stock",
		"opening_ledger",
		# RTV-111 (posting feed 1.24.0-draft): parsed, posted and reported (connector-health 1.8.0-draft, RTV-172).
		"drawer_cash",
		# RTV-32 (posting feed 1.29.0-draft): parsed, posted and reported (connector-health 1.8.0-draft, RTV-172).
		"stock_write_off",
	}
)

# 012 ReversalRef.reversalKind enum.
REVERSAL_KINDS: frozenset[str] = frozenset({"void", "refund", "return"})

# 012 SaleTender.method enum (RT-10 D2 pilot methods, plus RT-1114 `voucher` from posting-feed
# 1.12.0-draft, RT-1098 decision 4A). A voucher tender settles through a `voucher` row of the tender
# Mode of Payment map like any other method (RT-1330, R-4b), as a Paid SI `payments` row; without a
# map row it fails closed (UnmappedTender → validation), never an unpaid SI. RTV-170 (posting-feed
# 1.30.0-draft): `mobile_wallet` and `instapay`, paid from the customer's phone and recorded by the
# cashier, settle the same way, each through its own row.
TENDER_METHODS: frozenset[str] = frozenset({"cash", "card_external", "voucher", "mobile_wallet", "instapay"})

# 012 SaleLine.trackingMode enum (RT-450, 1.10.0-draft); null is "no profile determined".
TRACKING_MODES: frozenset[str] = frozenset({"none", "batch", "serial"})

# RTV-134 (feed 1.26.0-draft): the VAT categories of a sale line (``SaleLine.vatTreatment``).
VAT_TREATMENTS: frozenset[str] = frozenset({"standard", "zero_rated", "exempt", "other", "unclassified"})

# 012 NonNegativeDecimalAmount and SaleTender.reference patterns (posting-feed.yaml). Python `$` also
# accepts a trailing "\n" while the contract's ECMA `$` does not, so they end in `\Z` (RT-875, RT-915)
# and are applied with fullmatch.
_NON_NEGATIVE_DECIMAL_RE = re.compile(r"^\d{1,15}(\.\d{1,4})?\Z", re.ASCII)
# 012 PositiveDecimalAmount (RT-417): strictly positive, so "0", "0.00" and "000.0" are refused. The `$` in
# the lookahead is the contract's own text (contracts/check compares it); the closing `\Z` still refuses a
# trailing newline, so "0\n" and "5\n" never match.
_POSITIVE_DECIMAL_RE = re.compile(r"^(?!0+(?:\.0+)?$)\d{1,15}(\.\d{1,4})?\Z", re.ASCII)
_TENDER_REFERENCE_RE = re.compile(r"^[A-Z0-9]{1,6}\Z")
# 012 SaleTender.tenderRef (`format: uuid`, RT-359): the canonical hyphenated 8-4-4-4-12 form only.
# uuid.UUID() would also take braces, a urn:uuid: prefix or no hyphens.
_TENDER_REF_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
# RFC 3339 ``date-time`` (full-date "T" full-time with seconds and an offset); fromisoformat alone
# also accepts forms without seconds or in basic format, and some Pythons normalize 24:00 to the next
# midnight — so hour/minute/second/offset ranges are part of the grammar (Codex P2, PR #49).
# RFC 3339 ``full-date`` (a calendar date): fromisoformat on 3.11+ also takes ISO week dates.
_CALENDAR_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_RFC3339_DATE_TIME_RE = re.compile(
	r"^\d{4}-\d{2}-\d{2}[Tt]([01]\d|2[0-3]):[0-5]\d:[0-5]\d(\.\d+)?([Zz]|[+-]([01]\d|2[0-3]):[0-5]\d)$"
)
# 012 ReturnLine.quantity pattern (`\Z` for `$`, as above); the connector additionally requires > 0.
_RETURN_QUANTITY_RE = re.compile(r"^\d{1,13}(\.\d{1,6})?\Z", re.ASCII)


class MissingErpnextItemRef(Exception):
	"""An offered SaleLine lacks ``erpnextItemRef`` — an upstream 012 contract violation.

	Per rider R2 every offered line is DP2-pre-resolved; observing one without the ref is a
	STOP-and-raise (the connector never substitutes a "Misc" item — R3). Mapped to a
	``permanently_rejected`` / ``validation`` outcome by the caller (FR-006/008).
	"""


@dataclass(frozen=True)
class ErpnextItemRef:
	"""012 ``ErpnextItemRef`` — generic ``{doctype:"Item", name}`` addressing (O-6)."""

	doctype: str
	name: str

	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> ErpnextItemRef:
		doctype = wire.get("doctype")
		if doctype != "Item":
			raise ValueError(f"ErpnextItemRef.doctype must be 'Item', got {doctype!r}")
		return cls(doctype="Item", name=str(wire["name"]))


@dataclass(frozen=True)
class ErpnextDocumentRef:
	"""012 ``ErpnextDocumentRef`` — generic addressing for a submitted ERPNext document."""

	doctype: str
	name: str

	def to_wire(self) -> dict[str, str]:
		return {"doctype": self.doctype, "name": self.name}


# Reversal kinds that carry their own persisted business date (RT-63 P2; a legacy refund has none).
_DATED_REVERSAL_KINDS: frozenset[str] = frozenset({"void", "return"})


def _omitted_or_value(wire: Mapping[str, object], field: str) -> object:
	"""``None`` only when ``field`` is OMITTED; an explicit JSON null is malformed (PR #49 review).

	The schema types these fields as strings: only an older Backend-Core that omits them gets the
	RT-49 fallback, never a modern payload that sends null (it would silently post on the sale's day).
	"""
	if field not in wire:
		return None
	value = wire[field]
	if value is None:
		raise ValueError(f"ReversalRef.{field} must be omitted or a string, not null (RT-63)")
	return value


def _optional_instant(wire: Mapping[str, object], field: str) -> str | None:
	"""An optional RFC 3339 ``date-time`` string, validated (never re-formatted)."""
	value = _omitted_or_value(wire, field)
	if value is None:
		return None
	if not isinstance(value, str) or not _RFC3339_DATE_TIME_RE.match(value):
		raise ValueError(
			f"ReversalRef.{field} must be an RFC 3339 date-time string (seconds and a timezone offset, "
			f"Z or ±hh:mm), got {value!r}"
		)
	try:
		# The grammar guarantees an offset; this catches out-of-range values (month 13, hour 25).
		datetime.fromisoformat(value.upper().replace("Z", "+00:00"))
	except ValueError:
		raise ValueError(f"ReversalRef.{field} is not a valid date-time: {value!r}") from None
	return value


def _optional_date(wire: Mapping[str, object], field: str) -> str | None:
	"""An optional ISO ``date`` (YYYY-MM-DD) string, validated."""
	value = _omitted_or_value(wire, field)
	if value is None:
		return None
	if not isinstance(value, str) or not _CALENDAR_DATE_RE.match(value):
		raise ValueError(f"ReversalRef.{field} must be a YYYY-MM-DD date string, got {value!r}")
	try:
		date.fromisoformat(value)
	except ValueError:
		raise ValueError(f"ReversalRef.{field} is not a valid date: {value!r}") from None
	return value


def _require_object(wire: object, name: str) -> Mapping[str, object]:
	"""A wire element must be a JSON object; anything else is a malformed item (ValueError)."""
	if not isinstance(wire, Mapping):
		raise ValueError(f"{name} must be an object, got {type(wire).__name__}")
	return wire


def _non_negative_amount(wire: Mapping[str, object], field: str, name: str) -> str:
	value = wire.get(field)
	if not isinstance(value, str) or not _NON_NEGATIVE_DECIMAL_RE.fullmatch(value):
		raise ValueError(f"{name}.{field} must be a non-negative exact-decimal string, got {value!r}")
	return value


# OD-11 Hybrid (RT-1340): the rt_line_ref a promotion give-back row is stamped with is its reward line's
# lineRef plus this suffix (46 of the custom field's 64 characters). It names no sale line.
GIVE_BACK_REF_SUFFIX = "#give-back"


def is_give_back_ref(line_ref: object) -> bool:
	"""Whether an ``rt_line_ref`` stamps a promotion give-back row rather than a sale line."""
	return isinstance(line_ref, str) and line_ref.endswith(GIVE_BACK_REF_SUFFIX)


@dataclass(frozen=True)
class ReturnLine:
	"""012 ``ReturnLine`` (RT-14 D1): one returned sale line, priced by Backend-Core.

	Non-negative MAGNITUDES (the connector negates them on the credit note); ``line_ref`` points at
	``sale.lines[].lineRef``. Backend-Core prices it by the cumulative-difference rule, so a line's
	returns sum to its amount exactly.

	Feed 1.13.0-draft (OD-11, RT-1367): ``promotion_clawback_amount`` is this line's part of an offer
	discount clawed back on the return (option A), ``promotion_give_back_amount`` the discount of an
	earlier clawback this reward line gives back (Hybrid). Both are optional non-negative magnitudes,
	omitted when 0 (``None``); Backend-Core allocates them and the connector never works them out.
	"""

	line_ref: str
	quantity: str
	line_amount: str
	tax_amount: str | None = None
	promotion_clawback_amount: str | None = None
	promotion_give_back_amount: str | None = None

	@classmethod
	def from_wire(cls, wire: object) -> ReturnLine:
		w = _require_object(wire, "ReturnLine")
		line_ref = w.get("lineRef")
		if not isinstance(line_ref, str) or not line_ref:
			raise ValueError(f"ReturnLine.lineRef must be a non-empty string, got {line_ref!r}")
		quantity = w.get("quantity")
		if (
			not isinstance(quantity, str)
			or not _RETURN_QUANTITY_RE.fullmatch(quantity)
			or Decimal(quantity) <= 0
		):
			raise ValueError(f"ReturnLine.quantity must be a positive exact-decimal string, got {quantity!r}")
		line_amount = _non_negative_amount(w, "lineAmount", "ReturnLine")
		tax_amount = (
			None if w.get("taxAmount") is None else _non_negative_amount(w, "taxAmount", "ReturnLine")
		)
		return cls(
			line_ref=line_ref,
			quantity=quantity,
			line_amount=line_amount,
			tax_amount=tax_amount,
			promotion_clawback_amount=_optional_amount(w, "promotionClawbackAmount"),
			promotion_give_back_amount=_optional_amount(w, "promotionGiveBackAmount"),
		)


def _optional_amount(wire: Mapping[str, object], field: str) -> str | None:
	"""An optional ``ReturnLine`` amount: absent is ``None``; present must be a non-negative decimal string."""
	return _non_negative_amount(wire, field, "ReturnLine") if field in wire else None


@dataclass(frozen=True)
class RefundTender:
	"""012 ``RefundTender`` (RT-14 D3): one cash payout of a ``return``. Cash only; no reference."""

	method: str
	amount: str

	@classmethod
	def from_wire(cls, wire: object) -> RefundTender:
		w = _require_object(wire, "RefundTender")
		if w.get("method") != "cash":
			raise ValueError(f"RefundTender.method must be 'cash' (RT-14 D3), got {w.get('method')!r}")
		if "reference" in w:
			raise ValueError("RefundTender carries no reference (012 additionalProperties: false)")
		return cls(method="cash", amount=_non_negative_amount(w, "amount", "RefundTender"))


@dataclass(frozen=True)
class ReceivableAdjustment:
	"""012 ``ReceivableAdjustment`` (RTV-112): the part of a credit sale's reversal that lowers the payer's debt.

	Backend-Core computes it; the connector only checks that it and the cash paid out add up to the credit
	note. ``adjustment_ref`` is written to the credit note's remarks.
	"""

	adjustment_ref: str
	amount: str

	@classmethod
	def from_wire(cls, wire: object) -> ReceivableAdjustment:
		w = _require_object(wire, "ReceivableAdjustment")
		ref = w.get("adjustmentRef")
		if not isinstance(ref, str) or not _TENDER_REF_RE.fullmatch(ref):
			raise ValueError(
				f"ReceivableAdjustment.adjustmentRef must be a canonical uuid string, got {ref!r}"
			)
		amount = w.get("amount")
		if not isinstance(amount, str) or not _POSITIVE_DECIMAL_RE.fullmatch(amount):
			raise ValueError(
				f"ReceivableAdjustment.amount must be a strictly positive exact-decimal string, got {amount!r}"
			)
		return cls(adjustment_ref=ref, amount=amount)


def _parse_list(raw: object, field: str, parse) -> tuple:
	if not isinstance(raw, list):
		raise ValueError(f"ReversalRef.{field} must be a list, got {type(raw).__name__}")
	return tuple(parse(item) for item in raw)


def _parse_return_parts(kind: str, wire: Mapping[str, object]) -> tuple[tuple, tuple]:
	"""``(returnLines, refundTenders)``: required lines on a ``return``; both forbidden elsewhere."""
	raw_lines, raw_tenders = wire.get("returnLines"), wire.get("refundTenders")
	if kind != "return":
		for field, raw in (("returnLines", raw_lines), ("refundTenders", raw_tenders)):
			if raw is not None:
				raise ValueError(f"ReversalRef.{field} is only allowed on a return, not {kind!r}")
		return (), ()
	if not raw_lines:
		raise ValueError("a return must carry at least one ReversalRef.returnLines entry (012 minItems: 1)")
	lines = _parse_list(raw_lines, "returnLines", ReturnLine.from_wire)
	refs = [line.line_ref for line in lines]
	if len(set(refs)) != len(refs):
		raise ValueError(f"ReversalRef.returnLines has a duplicate lineRef: {refs}")
	tenders = () if raw_tenders is None else _parse_list(raw_tenders, "refundTenders", RefundTender.from_wire)
	return lines, tenders


@dataclass(frozen=True)
class ReversalRef:
	"""012 ``ReversalRef`` — provenance of the original sale a reversal targets (O-4).

	RT-16 / RT-63 (decision 10348): ``recorded_at`` is the reversal's server event time and
	``business_date`` its own business day. Both are optional on parse — an older Backend-Core sends
	neither and the connector falls back to the RT-49 sale-derived stamp.
	"""

	source_system: str
	external_id: str
	reversal_kind: str
	recorded_at: str | None = None
	business_date: str | None = None
	# RT-16 / RT-14 D1+D3: only on a `return` — the returned lines and how the cash was paid out.
	return_lines: tuple[ReturnLine, ...] = ()
	refund_tenders: tuple[RefundTender, ...] = ()
	# RTV-112: only on a `void` or `return` of a credit sale whose reversal lowers the payer's debt.
	receivable_adjustment: ReceivableAdjustment | None = None

	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> ReversalRef:
		kind = str(wire["reversalKind"])
		if kind not in REVERSAL_KINDS:
			raise ValueError(f"reversalKind must be one of {sorted(REVERSAL_KINDS)}, got {kind!r}")
		recorded_at = _optional_instant(wire, "recordedAt")
		return_lines, refund_tenders = _parse_return_parts(kind, wire)
		raw_adjustment = wire.get("receivableAdjustment")
		if raw_adjustment is not None and kind not in ("void", "return"):
			raise ValueError(
				f"ReversalRef.receivableAdjustment is only allowed on a void or return, not {kind!r}"
			)
		business_date = _optional_date(wire, "businessDate")
		if business_date is not None and recorded_at is None:
			# Only BOTH-absent is the older-Backend-Core fallback: a lone day would be ignored by the
			# stamp selector and the reversal silently posted on the sale's day (PR #49 review).
			raise ValueError(f"ReversalRef for {kind!r} carries businessDate but no recordedAt (RT-63)")
		if kind == "return" and recorded_at is None:
			# A return exists only on feed 1.3, which always carries the reversal's own time + day.
			raise ValueError("a return must carry reversalOf.recordedAt and businessDate (RT-63)")
		if kind in _DATED_REVERSAL_KINDS and recorded_at is not None and business_date is None:
			# posting-feed 1.3: a void/return carries its own businessDate. A time without its day
			# cannot be stamped correctly (and must never silently fall back to the sale's day).
			raise ValueError(f"ReversalRef for {kind!r} carries recordedAt but no businessDate (RT-63)")
		return cls(
			source_system=str(wire["sourceSystem"]),
			external_id=str(wire["externalId"]),
			reversal_kind=kind,
			recorded_at=recorded_at,
			business_date=business_date,
			return_lines=return_lines,
			refund_tenders=refund_tenders,
			receivable_adjustment=(
				None if raw_adjustment is None else ReceivableAdjustment.from_wire(raw_adjustment)
			),
		)


@dataclass(frozen=True)
class SaleTender:
	"""012 ``SaleTender`` — one way the sale was paid (RT-10 D1/D2), amount NET of change.

	Parsed strictly: an unknown method, a non-string / negative / over-precise amount, a reference
	on ``cash`` or a reference outside the short card-terminal pattern raises ``ValueError``, which
	the transport isolates as ``malformed_work_item`` → ``validation``. The connector never guesses
	or repairs a tender (Principle VI). ``reference`` is the terminal's short reference, never card data.

	RT-361 (feed 1.7.0-draft, RT-359): the optional ``tenderRef`` (canonical uuid) and ``sequence``
	(integer >= 1) are parsed strictly too. Neither is written to the ERPNext document (RT-264 D4):
	``sequence`` orders the payment rows and ``tenderRef`` goes to the Connector's own log only. A
	tender without ``tenderRef`` is a legacy tender (one per method). Other unknown keys are still
	ignored, as the feed's rollout order expects.

	RT-1330 (feed 1.12.0-draft, RT-1114): ``redemptionId`` (canonical uuid, the Backend-Core voucher
	redemption that paid the tender) is required on a ``voucher`` tender and refused on any other
	method; it is evidence only, never written to the ERPNext document and never used to price or map.
	"""

	method: str
	amount: str
	reference: str | None = None
	tender_ref: str | None = None
	sequence: int | None = None
	redemption_id: str | None = None

	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> SaleTender:
		if not isinstance(wire, Mapping):
			# Greptile PR #48: `.get()` on a scalar raised AttributeError, which the transport does
			# not isolate, so one bad item aborted the page. ValueError is isolated per item.
			raise ValueError(f"SaleTender must be an object, got {type(wire).__name__}")
		method = wire.get("method")
		if method not in TENDER_METHODS:
			raise ValueError(f"SaleTender.method must be one of {sorted(TENDER_METHODS)}, got {method!r}")
		amount = wire.get("amount")
		if not isinstance(amount, str) or not _NON_NEGATIVE_DECIMAL_RE.fullmatch(amount):
			raise ValueError(f"SaleTender.amount must be a non-negative exact-decimal string, got {amount!r}")
		reference = wire.get("reference")
		if reference is not None:
			if method == "cash":
				raise ValueError("SaleTender.reference is not allowed on cash (012)")
			if not isinstance(reference, str) or not _TENDER_REFERENCE_RE.fullmatch(reference):
				raise ValueError(f"SaleTender.reference must match ^[A-Z0-9]{{1,6}}$, got {reference!r}")
		return cls(
			method=str(method),
			amount=amount,
			reference=reference,
			tender_ref=_parse_tender_ref(wire.get("tenderRef")),
			sequence=_parse_tender_sequence(wire.get("sequence")),
			redemption_id=_parse_redemption_id(method, wire.get("redemptionId")),
		)


def _parse_tender_ref(raw: object) -> str | None:
	"""``SaleTender.tenderRef`` (RT-359): absent / null → a legacy tender; else a canonical uuid."""
	if raw is None:
		return None
	if not isinstance(raw, str) or not _TENDER_REF_RE.fullmatch(raw):
		raise ValueError(f"SaleTender.tenderRef must be a canonical uuid string, got {raw!r}")
	return raw


def _parse_redemption_id(method: object, raw: object) -> str | None:
	"""``SaleTender.redemptionId`` (RT-1114): a canonical uuid on a ``voucher`` tender, absent elsewhere.

	A ``voucher`` tender without it, or any other method carrying it, is a contract violation: it
	raises ``ValueError`` (``malformed_work_item`` → ``validation``), never a guessed repair. An
	explicit ``null`` counts as absent.
	"""
	if method != "voucher":
		if raw is not None:
			raise ValueError(
				f"SaleTender.redemptionId is only allowed on a voucher tender, got it on {method!r}"
			)
		return None
	if not isinstance(raw, str) or not _TENDER_REF_RE.fullmatch(raw):
		raise ValueError(
			f"SaleTender.redemptionId must be a canonical uuid string on a voucher tender, got {raw!r}"
		)
	return raw


def _parse_tender_sequence(raw: object) -> int | None:
	"""``SaleTender.sequence`` (RT-359): absent / null → none; else an integer >= 1.

	``type(raw) is int`` on purpose: ``bool`` is an ``int`` subclass, so ``true`` must not pass as 1,
	and ``1.0`` is not an integer on the wire.
	"""
	if raw is None:
		return None
	if type(raw) is not int or raw < 1:
		raise ValueError(f"SaleTender.sequence must be an integer >= 1, got {raw!r}")
	return raw


def _parse_tenders(raw: object) -> tuple[SaleTender, ...]:
	"""``Sale.tenders``: absent / null / empty → ``()`` (tender-unknown, RT-10 D8); else each parsed.

	RT-359 per-sale rules: ``tenderRef`` and ``sequence`` are each unique within the sale. A
	duplicate raises ``ValueError`` (``malformed_work_item`` → ``validation``), never a guessed order.
	"""
	if raw is None:
		return ()
	if not isinstance(raw, list):
		raise ValueError(f"Sale.tenders must be a list, got {type(raw).__name__}")
	tenders = tuple(SaleTender.from_wire(t) for t in raw)
	_assert_unique([t.tender_ref and t.tender_ref.lower() for t in tenders], "tenderRef")  # uuid case-blind
	_assert_unique([t.sequence for t in tenders], "sequence")
	_assert_unique([t.redemption_id and t.redemption_id.lower() for t in tenders], "redemptionId")
	return tenders


def _assert_unique(values: list[object], field: str) -> None:
	"""Raise ``ValueError`` when a non-null ``field`` value repeats within one sale's tenders."""
	present = [v for v in values if v is not None]
	if len(present) != len(set(present)):
		raise ValueError(f"Sale.tenders: SaleTender.{field} must be unique within the sale, got {present!r}")


@dataclass(frozen=True)
class SaleResponsibility:
	"""012 ``SaleResponsibility`` (RT-417 / RT-419) — one payer's gross share of the sale.

	``payer_external_ref`` is the payer's ERPNext Customer link; ``None`` (an explicit null) and a blank
	string parse, and the builder rejects them as an unmapped payer (:class:`errors.UnmappedPayer`), which
	says exactly why. Everything else is parsed strictly (``ValueError`` → ``malformed_work_item`` →
	``validation``): the amount is a strictly positive exact-decimal string and ``sequence`` an integer
	>= 1. Not a receivable: no balance, no state.
	"""

	payer_external_ref: str | None
	amount: str
	sequence: int

	@classmethod
	def from_wire(cls, wire: object) -> SaleResponsibility:
		if not isinstance(wire, Mapping):
			raise ValueError(f"SaleResponsibility must be an object, got {type(wire).__name__}")
		ref = wire.get("payerExternalRef")
		if ref is not None and not isinstance(ref, str):
			raise ValueError(f"SaleResponsibility.payerExternalRef must be a string or null, got {ref!r}")
		amount = wire.get("amount")
		if not isinstance(amount, str) or not _POSITIVE_DECIMAL_RE.fullmatch(amount):
			raise ValueError(
				f"SaleResponsibility.amount must be a strictly positive exact-decimal string, got {amount!r}"
			)
		sequence = wire.get("sequence")
		if type(sequence) is not int or sequence < 1:
			raise ValueError(f"SaleResponsibility.sequence must be an integer >= 1, got {sequence!r}")
		return cls(payer_external_ref=ref, amount=amount, sequence=sequence)


def _parse_responsibilities(raw: object) -> tuple[SaleResponsibility, ...]:
	"""``Sale.responsibilities`` (RT-417): omitted → ``()``; else exactly one strictly parsed entry.

	The contract caps the list at ``maxItems: 1`` (one Sales Invoice per work item, RT-419 decision), so a
	second payer is a ``ValueError`` (→ ``validation``), never a split or a guess. An explicit ``null``, an
	empty list or a non-list is refused too: letting any of them fall through to "no responsibilities"
	would post a credit sale on the store's Customer, the wrong debtor (the RT-417 ROLLOUT ORDER).
	"""
	if raw is _ABSENT:
		return ()
	if not isinstance(raw, list) or len(raw) != 1:
		raise ValueError(
			"Sale.responsibilities must be a list of exactly one payer share (012 minItems/maxItems 1: one "
			f"Sales Invoice per work item), got {raw!r}"
		)
	return (SaleResponsibility.from_wire(raw[0]),)


@dataclass(frozen=True)
class SaleLine:
	"""012 ``SaleLine`` — a frozen 008 sale-line snapshot carrying the resolved Item identity.

	Money fields are exact-decimal strings (never float — FR-009 / `DecimalAmount`).
	"""

	line_name: str
	unit_price: str
	currency_code: str
	quantity: str
	line_amount: str
	unit: str
	erpnext_item_ref: ErpnextItemRef
	tax_amount: str | None = None
	tenant_product_ref: str | None = None
	# RT-16 / RT-14 D6: stable line identity (= sale_lines.id) from feed 1.3; a return points at it.
	line_ref: str | None = None
	# RT-452 (feed 1.10.0-draft, RT-450): the frozen ERPNext Batch name (``erpnextBatchRef.name``) and
	# the Catalog Tracking Profile mode. Both None when omitted or null (an untracked or older feed).
	erpnext_batch_ref: str | None = None
	tracking_mode: str | None = None
	# RTV-134: the VAT category of the line's product; None when the feed does not carry it.
	vat_treatment: str | None = None

	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> SaleLine:
		if "erpnextItemRef" not in wire or wire.get("erpnextItemRef") is None:
			raise MissingErpnextItemRef(
				f"offered SaleLine {wire.get('lineName')!r} carries no erpnextItemRef "
				"(rider R2 — every offered line is DP2-pre-resolved)"
			)
		return cls(
			line_name=str(wire["lineName"]),
			unit_price=str(wire["unitPrice"]),
			currency_code=str(wire["currencyCode"]),
			quantity=str(wire["quantity"]),
			line_amount=str(wire["lineAmount"]),
			unit=str(wire["unit"]),
			erpnext_item_ref=ErpnextItemRef.from_wire(wire["erpnextItemRef"]),  # type: ignore[arg-type]
			tax_amount=None if wire.get("taxAmount") is None else str(wire["taxAmount"]),
			tenant_product_ref=(
				None if wire.get("tenantProductRef") is None else str(wire["tenantProductRef"])
			),
			line_ref=None if wire.get("lineRef") is None else str(wire["lineRef"]),
			erpnext_batch_ref=_parse_batch_ref(wire.get("erpnextBatchRef")),
			tracking_mode=_parse_tracking_mode(wire.get("trackingMode")),
			vat_treatment=_parse_vat_treatment(wire.get("vatTreatment")),
		)


def _parse_vat_treatment(raw: object) -> str | None:
	"""``SaleLine.vatTreatment``: absent / null → None; a category this Connector does not know is refused
	for that item, never posted at the standard rate."""
	if raw is None:
		return None
	if not isinstance(raw, str) or raw not in VAT_TREATMENTS:
		raise ValueError(
			f"SaleLine.vatTreatment must be one of {sorted(VAT_TREATMENTS)} or null, got {raw!r}"
		)
	return raw


def _parse_batch_ref(raw: object, where: str = "SaleLine.erpnextBatchRef") -> str | None:
	"""012 ``ErpnextBatchRef`` (RT-450): absent / null → None; else a strict ``{doctype: "Batch", name}``.

	The Connector applies the name as given and never maps a lot code to a Batch (G7-11).
	"""
	if raw is None:
		return None
	if not isinstance(raw, Mapping) or raw.get("doctype") != "Batch":
		raise ValueError(f"{where} must be a Batch reference, got {raw!r}")
	name = raw.get("name")
	if not isinstance(name, str) or not name:
		raise ValueError(f"{where}.name must be a non-empty string, got {name!r}")
	return name


def _parse_tracking_mode(raw: object) -> str | None:
	"""012 ``SaleLine.trackingMode`` (RT-450): absent / null → None; else one of :data:`TRACKING_MODES`."""
	if raw is None:
		return None
	# isinstance first: `in` on a frozenset hashes ``raw``, and an object would raise TypeError, which
	# the transport does not isolate per item (only ValueError is, Greptile PR #48).
	if not isinstance(raw, str) or raw not in TRACKING_MODES:
		raise ValueError(
			f"SaleLine.trackingMode must be one of {sorted(TRACKING_MODES)} or null, got {raw!r}"
		)
	return str(raw)


@dataclass(frozen=True)
class Sale:
	"""012 ``Sale`` — wire projection of a captured 008 sale (header + lines)."""

	sale_ref: str
	store_id: str
	currency_code: str
	pos_total: str
	occurred_at: str
	business_date: str
	source_system: str
	external_id: str
	lines: tuple[SaleLine, ...]
	# RT-78: how the sale was paid. Empty = tender-unknown (posted unpaid, as before — RT-10 D8).
	tenders: tuple[SaleTender, ...] = ()
	# RT-331: the frozen ERP warehouse ({doctype: "Warehouse", name}) from Backend-Core's resolution
	# (012 1.6.0-draft). None for an intent created before the freeze: the local warehouse map applies.
	warehouse_ref: dict | None = None
	# RT-419 (feed 1.8.0-draft, RT-417): who owes how much. Empty = the legacy sale (the store's Customer);
	# non-empty (exactly one, today) = the debtor is the payer's Customer.
	responsibilities: tuple[SaleResponsibility, ...] = ()

	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> Sale:
		# 012 Sale.lines is minItems: 1 — an empty lines array is an upstream contract
		# violation; raise rather than build an invoice with no items (F-012).
		raw_lines = wire["lines"]
		if not raw_lines:
			raise ValueError("Sale.lines must carry at least one line (012 minItems: 1)")
		lines = tuple(SaleLine.from_wire(line) for line in raw_lines)  # type: ignore[union-attr]
		refs = [line.line_ref for line in lines if line.line_ref is not None]
		if len(set(refs)) != len(refs):
			# lineRef = sale_lines.id (unique per sale). A duplicate would post two invoice rows with
			# one rt_line_ref and make every later return of that line unmatchable (PR #50 review).
			raise ValueError(f"Sale.lines carries a duplicate lineRef: {refs}")
		return cls(
			sale_ref=str(wire["saleRef"]),
			store_id=str(wire["storeId"]),
			currency_code=str(wire["currencyCode"]),
			pos_total=str(wire["posTotal"]),
			occurred_at=str(wire["occurredAt"]),
			business_date=str(wire["businessDate"]),
			source_system=str(wire["sourceSystem"]),
			external_id=str(wire["externalId"]),
			lines=lines,
			tenders=_parse_tenders(wire.get("tenders")),
			warehouse_ref=_parse_warehouse_ref(wire.get("warehouseRef", _ABSENT)),
			responsibilities=_parse_responsibilities(wire.get("responsibilities", _ABSENT)),
		)


# An omitted optional field (the legacy, pre-freeze shape) — distinct from an explicit ``null``,
# which the 012 contract does not allow for ``resolutionVersion`` / ``warehouseRef`` (PR #60 review).
_ABSENT = object()


def _parse_warehouse_ref(raw: object, where: str = "Sale.warehouseRef") -> dict | None:
	"""012 ``ErpnextWarehouseRef`` (RT-331): a strict ``{doctype: "Warehouse", name}`` or absent (never null)."""
	if raw is _ABSENT:
		return None
	if not isinstance(raw, Mapping) or raw.get("doctype") != "Warehouse":
		raise ValueError(f"{where} must be a Warehouse reference, got {raw!r}")
	name = raw.get("name")
	if not isinstance(name, str) or not name:
		raise ValueError(f"{where}.name must be a non-empty string, got {name!r}")
	return {"doctype": "Warehouse", "name": name}


def _parse_site_timezone(raw: object) -> str | None:
	if raw is None:
		return None
	if not isinstance(raw, str) or not raw:
		raise ValueError(f"siteTimezone must be a time zone name, got {raw!r}")
	return raw


def _parse_resolution_version(raw: object) -> int | None:
	"""012 ``resolutionVersion`` (RT-331): a positive integer or absent, never null (a bool is not an integer)."""
	if raw is _ABSENT:
		return None
	if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
		raise ValueError(f"resolutionVersion must be a positive integer, got {raw!r}")
	return raw


def _assert_return_lines_point_at_sale_lines(reversal_of: ReversalRef, sale: Sale) -> None:
	"""Every returned ``lineRef`` must name a line of the sale snapshot (RT-14 D6) — else malformed."""
	known = {line.line_ref for line in sale.lines if line.line_ref is not None}
	stray = [r.line_ref for r in reversal_of.return_lines if r.line_ref not in known]
	if stray:
		raise ValueError(f"ReturnLine.lineRef {stray} does not name a line of the sale snapshot")


# RT-1422: the most rows one count chunk (one Stock Reconciliation) holds (CountPosting.lines maxItems).
_COUNT_MAX_ROWS = 100


# The keys the flat count schemas allow (additionalProperties: false). A supplied valuation rate, a Batch,
# a serial or a Retail variance is not one of them: it is refused, never silently dropped (G6-2, G6-3).
_COUNT_LINE_KEYS = ("lineSeq", "erpnextItemRef", "warehouseRef", "countedQuantity", "unit")
_COUNT_BODY_KEYS = (
	"countSessionRef",
	"chunk",
	"chunkCount",
	"storeId",
	"mappingBucketRef",
	"postingDatetime",
	"lines",
)


def _reject_unknown_keys(
	wire: Mapping[str, object], allowed: tuple[str, ...], name: str, contract: str = "count"
) -> None:
	extra = sorted(set(wire) - set(allowed))
	if extra:
		code = (
			"valuation_rate_forbidden"
			if any("rate" in k.lower() or "valuation" in k.lower() for k in extra)
			else "invalid_shape"
		)
		raise ValueError(
			f"{code}: {name} carries field(s) the {contract} contract forbids: {', '.join(extra)}"
		)


@dataclass(frozen=True)
class CountPostingLine:
	"""012 ``CountPostingLine`` (RT-1421/RT-1422) — the ABSOLUTE counted quantity of one Item at one Warehouse."""

	line_seq: int
	item_code: str
	warehouse: str
	counted_quantity: str
	unit: str

	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> CountPostingLine:
		wire = _require_object(wire, "CountPostingLine")
		_reject_unknown_keys(wire, _COUNT_LINE_KEYS, "CountPostingLine")
		line_seq = wire["lineSeq"]
		if isinstance(line_seq, bool) or not isinstance(line_seq, int) or line_seq < 1:
			raise ValueError(f"CountPostingLine.lineSeq must be a positive integer, got {line_seq!r}")
		item = ErpnextItemRef.from_wire(
			_require_object(wire["erpnextItemRef"], "CountPostingLine.erpnextItemRef")
		)
		warehouse = _parse_warehouse_ref(wire["warehouseRef"])
		quantity = wire["countedQuantity"]
		# CountPostingLine.countedQuantity pattern, inline: a module-level constant would need a
		# tools/contracts-check config entry, and this leg adds none (RT-1422 changes no checker data).
		if not isinstance(quantity, str) or not re.fullmatch(
			r"[0-9]{1,13}(\.[0-9]{1,6})?", quantity, re.ASCII
		):
			raise ValueError(
				f"CountPostingLine.countedQuantity must be a non-negative decimal string, got {quantity!r}"
			)
		unit = wire["unit"]
		if not isinstance(unit, str) or not unit:
			raise ValueError("CountPostingLine.unit must be a non-empty string")
		return cls(
			line_seq=line_seq,
			item_code=item.name,
			warehouse=warehouse["name"],  # type: ignore[index]
			counted_quantity=quantity,
			unit=unit,
		)


@dataclass(frozen=True)
class CountPosting:
	"""012 ``CountPosting`` (RT-1421/RT-1422) — one chunk (at most 100 rows) of an approved physical count."""

	count_session_ref: str
	chunk: int
	chunk_count: int
	store_id: str
	mapping_bucket_ref: str
	posting_datetime: str
	lines: tuple[CountPostingLine, ...]

	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> CountPosting:
		wire = _require_object(wire, "CountPosting")
		_reject_unknown_keys(wire, _COUNT_BODY_KEYS, "CountPosting")
		chunk, chunk_count = wire["chunk"], wire["chunkCount"]
		for name, value in (("chunk", chunk), ("chunkCount", chunk_count)):
			if isinstance(value, bool) or not isinstance(value, int) or value < 1:
				raise ValueError(f"CountPosting.{name} must be a positive integer, got {value!r}")
		raw_lines = wire["lines"]
		if not isinstance(raw_lines, list) or not 1 <= len(raw_lines) <= _COUNT_MAX_ROWS:
			raise ValueError(f"CountPosting.lines must hold 1..{_COUNT_MAX_ROWS} rows")
		return cls(
			count_session_ref=str(wire["countSessionRef"]),
			chunk=chunk,  # type: ignore[arg-type]
			chunk_count=chunk_count,  # type: ignore[arg-type]
			store_id=str(wire["storeId"]),
			mapping_bucket_ref=str(wire["mappingBucketRef"]),
			posting_datetime=str(wire["postingDatetime"]),
			lines=_parse_list(raw_lines, "CountPosting.lines", CountPostingLine.from_wire),
		)


# RT-1514: the most rows one transfer leg (one Stock Entry) holds (the lines maxItems of both bodies).
_TRANSFER_MAX_ROWS = 100

# The keys the flat transfer schemas allow (additionalProperties: false). A valuation rate or a serial
# number is not one of them: it is refused, never silently dropped (serial transfers are refused).
_TRANSFER_DISPATCH_LINE_KEYS = (
	"lineSeq",
	"transferLineRef",
	"erpnextItemRef",
	"erpnextBatchRef",
	"quantity",
	"unit",
)
_TRANSFER_RECEIVE_LINE_KEYS = (
	"lineSeq",
	"dispatchLineSeq",
	"transferLineRef",
	"erpnextItemRef",
	"erpnextBatchRef",
	"quantity",
	"unit",
)
_TRANSFER_DISPATCH_KEYS = (
	"transferRef",
	"sourceStoreId",
	"destinationStoreId",
	"sourceWarehouseRef",
	"transitWarehouseRef",
	"postingDatetime",
	"lines",
)
_TRANSFER_RECEIVE_KEYS = (
	"transferRef",
	"receiptRef",
	"destinationStoreId",
	"transitWarehouseRef",
	"destinationWarehouseRef",
	"dispatchDocumentRef",
	"postingDatetime",
	"lines",
)


def _transfer_quantity(raw: object, where: str) -> str:
	"""A strictly positive exact decimal (at most 13 integer and 6 fractional digits), inline like the count one."""
	if not isinstance(raw, str) or not re.fullmatch(
		r"(?!0+(?:\.0+)?\Z)[0-9]{1,13}(\.[0-9]{1,6})?", raw, re.ASCII
	):
		raise ValueError(f"{where}.quantity must be a strictly positive decimal string, got {raw!r}")
	return raw


def _positive_int(raw: object, where: str) -> int:
	if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
		raise ValueError(f"{where} must be a positive integer, got {raw!r}")
	return raw


def _non_empty_str(raw: object, where: str) -> str:
	if not isinstance(raw, str) or not raw:
		raise ValueError(f"{where} must be a non-empty string")
	return raw


def _transfer_rows(raw: object, where: str, parse) -> tuple:  # type: ignore[no-untyped-def]
	if not isinstance(raw, list) or not 1 <= len(raw) <= _TRANSFER_MAX_ROWS:
		raise ValueError(f"{where}.lines must hold 1..{_TRANSFER_MAX_ROWS} rows")
	return _parse_list(raw, f"{where}.lines", parse)


@dataclass(frozen=True)
class ErpnextStockEntryRef:
	"""012 ``ErpnextStockEntryRef`` (RT-1512/RT-1514) — a submitted ERPNext Stock Entry (the dispatch document)."""

	name: str

	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> ErpnextStockEntryRef:
		wire = _require_object(wire, "ErpnextStockEntryRef")
		if wire["doctype"] != "Stock Entry":
			raise ValueError(f"ErpnextStockEntryRef must be a Stock Entry reference, got {wire['doctype']!r}")
		return cls(name=_non_empty_str(wire["name"], "ErpnextStockEntryRef.name (Stock Entry)"))


@dataclass(frozen=True)
class TransferDispatchLine:
	"""012 ``TransferDispatchLine`` — one dispatched quantity; ``line_seq`` is the dispatch Stock Entry row ``idx``."""

	line_seq: int
	transfer_line_ref: str
	item_code: str
	batch: str | None
	quantity: str
	unit: str

	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> TransferDispatchLine:
		wire = _require_object(wire, "TransferDispatchLine")
		_reject_unknown_keys(wire, _TRANSFER_DISPATCH_LINE_KEYS, "TransferDispatchLine", "transfer")
		item = ErpnextItemRef.from_wire(
			_require_object(wire["erpnextItemRef"], "TransferDispatchLine.erpnextItemRef")
		)
		return cls(
			line_seq=_positive_int(wire["lineSeq"], "TransferDispatchLine.lineSeq"),
			transfer_line_ref=_non_empty_str(wire["transferLineRef"], "TransferDispatchLine.transferLineRef"),
			item_code=item.name,
			batch=_parse_batch_ref(wire["erpnextBatchRef"], "TransferDispatchLine.erpnextBatchRef"),
			quantity=_transfer_quantity(wire["quantity"], "TransferDispatchLine"),
			unit=_non_empty_str(wire["unit"], "TransferDispatchLine.unit"),
		)


@dataclass(frozen=True)
class TransferDispatchPosting:
	"""012 ``TransferDispatchPosting`` — the dispatch leg of one shipment Transfer (one Stock Entry, add to transit)."""

	transfer_ref: str
	source_store_id: str
	destination_store_id: str
	source_warehouse: str
	transit_warehouse: str
	posting_datetime: str
	lines: tuple[TransferDispatchLine, ...]

	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> TransferDispatchPosting:
		wire = _require_object(wire, "TransferDispatchPosting")
		_reject_unknown_keys(wire, _TRANSFER_DISPATCH_KEYS, "TransferDispatchPosting", "transfer")
		source = _parse_warehouse_ref(
			wire["sourceWarehouseRef"], "TransferDispatchPosting.sourceWarehouseRef"
		)
		transit = _parse_warehouse_ref(
			wire["transitWarehouseRef"], "TransferDispatchPosting.transitWarehouseRef"
		)
		return cls(
			transfer_ref=_non_empty_str(wire["transferRef"], "TransferDispatchPosting.transferRef"),
			source_store_id=_non_empty_str(wire["sourceStoreId"], "TransferDispatchPosting.sourceStoreId"),
			destination_store_id=_non_empty_str(
				wire["destinationStoreId"], "TransferDispatchPosting.destinationStoreId"
			),
			source_warehouse=source["name"],  # type: ignore[index]
			transit_warehouse=transit["name"],  # type: ignore[index]
			posting_datetime=_non_empty_str(
				wire["postingDatetime"], "TransferDispatchPosting.postingDatetime"
			),
			lines=_transfer_rows(wire["lines"], "TransferDispatchPosting", TransferDispatchLine.from_wire),
		)


@dataclass(frozen=True)
class TransferReceiveLine:
	"""012 ``TransferReceiveLine`` — one received quantity, linked to its dispatch row by ``dispatch_line_seq``."""

	line_seq: int
	dispatch_line_seq: int
	transfer_line_ref: str
	item_code: str
	batch: str | None
	quantity: str
	unit: str

	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> TransferReceiveLine:
		wire = _require_object(wire, "TransferReceiveLine")
		_reject_unknown_keys(wire, _TRANSFER_RECEIVE_LINE_KEYS, "TransferReceiveLine", "transfer")
		item = ErpnextItemRef.from_wire(
			_require_object(wire["erpnextItemRef"], "TransferReceiveLine.erpnextItemRef")
		)
		return cls(
			line_seq=_positive_int(wire["lineSeq"], "TransferReceiveLine.lineSeq"),
			dispatch_line_seq=_positive_int(wire["dispatchLineSeq"], "TransferReceiveLine.dispatchLineSeq"),
			transfer_line_ref=_non_empty_str(wire["transferLineRef"], "TransferReceiveLine.transferLineRef"),
			item_code=item.name,
			batch=_parse_batch_ref(wire["erpnextBatchRef"], "TransferReceiveLine.erpnextBatchRef"),
			quantity=_transfer_quantity(wire["quantity"], "TransferReceiveLine"),
			unit=_non_empty_str(wire["unit"], "TransferReceiveLine.unit"),
		)


@dataclass(frozen=True)
class TransferReceivePosting:
	"""012 ``TransferReceivePosting`` — one receipt of a Transfer (one Stock Entry against the dispatch)."""

	transfer_ref: str
	receipt_ref: str
	destination_store_id: str
	transit_warehouse: str
	destination_warehouse: str
	dispatch_document: str
	posting_datetime: str
	lines: tuple[TransferReceiveLine, ...]

	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> TransferReceivePosting:
		wire = _require_object(wire, "TransferReceivePosting")
		_reject_unknown_keys(wire, _TRANSFER_RECEIVE_KEYS, "TransferReceivePosting", "transfer")
		transit = _parse_warehouse_ref(
			wire["transitWarehouseRef"], "TransferReceivePosting.transitWarehouseRef"
		)
		destination = _parse_warehouse_ref(
			wire["destinationWarehouseRef"], "TransferReceivePosting.destinationWarehouseRef"
		)
		return cls(
			transfer_ref=_non_empty_str(wire["transferRef"], "TransferReceivePosting.transferRef"),
			receipt_ref=_non_empty_str(wire["receiptRef"], "TransferReceivePosting.receiptRef"),
			destination_store_id=_non_empty_str(
				wire["destinationStoreId"], "TransferReceivePosting.destinationStoreId"
			),
			transit_warehouse=transit["name"],  # type: ignore[index]
			destination_warehouse=destination["name"],  # type: ignore[index]
			dispatch_document=ErpnextStockEntryRef.from_wire(
				_require_object(wire["dispatchDocumentRef"], "TransferReceivePosting.dispatchDocumentRef")
			).name,
			posting_datetime=_non_empty_str(
				wire["postingDatetime"], "TransferReceivePosting.postingDatetime"
			),
			lines=_transfer_rows(wire["lines"], "TransferReceivePosting", TransferReceiveLine.from_wire),
		)


# RT-1692 (posting feed 1.19.0-draft): the four purchase bodies (RT-1690 reserved them in 1.18.0-draft). Each
# is strict (additionalProperties: false): an unknown key is refused, never silently dropped.
_PURCHASE_MAX_ROWS = 200
_PURCHASE_SUPPLIER_KEYS = ("supplierRef", "name", "taxRegistrationNumber")
_PURCHASE_LINE_KEYS = ("lineRef", "erpnextItemRef", "quantity", "unit", "unitCost")
_PURCHASE_INVOICE_LINE_KEYS = ("lineRef", "receiptLineRef", "erpnextItemRef", "quantity", "unit", "unitCost")
_PURCHASE_RETURN_LINE_KEYS = ("lineRef", "receiptLineRef", "erpnextItemRef", "quantity", "unit")
_PURCHASE_RECEIPT_KEYS = (
	"receiptRef",
	"storeId",
	"supplier",
	"recordedAt",
	"supplierDeliveryNote",
	"currencyCode",
	"warehouseRef",
	"lines",
)
_PURCHASE_INVOICE_KEYS = (
	"invoiceRef",
	"basis",
	"supplier",
	"supplierInvoiceNumber",
	"dueDate",
	"recordedAt",
	"currencyCode",
	"vatApplies",
	"supplierTotal",
	"againstReceipts",
	"warehouseRef",
	"lines",
	"supplierInvoiceDate",
)
_SUPPLIER_PAYMENT_KEYS = (
	"paymentRef",
	"supplier",
	"method",
	"storeId",
	"reference",
	"recordedAt",
	"currencyCode",
	"amount",
	"allocations",
	"credits",
)
_SUPPLIER_PAYMENT_CREDIT_KEYS = ("returnExternalId", "amount")
_SUPPLIER_PAYMENT_ALLOCATION_KEYS = ("invoiceExternalId", "amount")
_PURCHASE_RETURN_KEYS = (
	"returnRef",
	"storeId",
	"supplier",
	"recordedAt",
	"reason",
	"receiptExternalId",
	"invoiceExternalId",
	"warehouseRef",
	"lines",
)


def _purchase_rows(raw: object, where: str, parse, limit: int = _PURCHASE_MAX_ROWS) -> tuple:  # type: ignore[no-untyped-def]
	if not isinstance(raw, list) or not 1 <= len(raw) <= limit:
		raise ValueError(f"{where} must hold 1..{limit} rows")
	return _parse_list(raw, where, parse)


def _purchase_quantity(raw: object, where: str) -> str:
	"""012 ``PurchaseQuantity``: strictly positive, at most 13 integer and 6 fractional digits."""
	if not isinstance(raw, str) or not re.fullmatch(
		r"(?!0+(?:\.0+)?\Z)[0-9]{1,13}(\.[0-9]{1,6})?", raw, re.ASCII
	):
		raise ValueError(f"{where}.quantity must be a strictly positive decimal string, got {raw!r}")
	return raw


def _optional_text(wire: Mapping[str, object], field: str, where: str, max_len: int) -> str | None:
	"""An optional nullable string of at most ``max_len`` characters (absent and null are both ``None``)."""
	value = wire.get(field)
	if value is None:
		return None
	if not isinstance(value, str) or len(value) > max_len:
		raise ValueError(f"{where}.{field} must be a string of at most {max_len} characters, got {value!r}")
	return value


def _bounded_str(raw: object, where: str, max_len: int) -> str:
	if not isinstance(raw, str) or not 1 <= len(raw) <= max_len:
		raise ValueError(f"{where} must be a string of 1..{max_len} characters")
	return raw


def _currency(raw: object, where: str) -> str:
	if not isinstance(raw, str) or not re.fullmatch(r"[A-Z]{3}", raw):
		raise ValueError(f"{where}.currencyCode must be an ISO 4217 code, got {raw!r}")
	return raw


def _positive_amount(wire: Mapping[str, object], field: str, name: str) -> str:
	value = wire.get(field)
	if not isinstance(value, str) or not _POSITIVE_DECIMAL_RE.fullmatch(value):
		raise ValueError(f"{name}.{field} must be a strictly positive exact-decimal string, got {value!r}")
	return value


@dataclass(frozen=True)
class PurchaseSupplier:
	"""012 ``PurchaseSupplier`` — the Retail Tower supplier, frozen with the intent; mirrored as an ERPNext Supplier."""

	supplier_ref: str
	name: str
	tax_registration_number: str | None

	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> PurchaseSupplier:
		wire = _require_object(wire, "PurchaseSupplier")
		_reject_unknown_keys(wire, _PURCHASE_SUPPLIER_KEYS, "PurchaseSupplier", "purchase")
		tax_id = wire.get("taxRegistrationNumber")
		if tax_id is not None and (not isinstance(tax_id, str) or not re.fullmatch(r"[0-9]{9}", tax_id)):
			raise ValueError(
				f"PurchaseSupplier.taxRegistrationNumber must be 9 digits or null, got {tax_id!r}"
			)
		return cls(
			supplier_ref=_non_empty_str(wire["supplierRef"], "PurchaseSupplier.supplierRef"),
			name=_bounded_str(wire["name"], "PurchaseSupplier.name", 140),
			tax_registration_number=tax_id,  # type: ignore[arg-type]
		)


@dataclass(frozen=True)
class PurchaseLine:
	"""012 ``PurchaseLine`` — one received quantity at its cost (net of VAT), every ERP reference resolved."""

	line_ref: str
	item_code: str
	quantity: str
	unit: str
	unit_cost: str

	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> PurchaseLine:
		wire = _require_object(wire, "PurchaseLine")
		_reject_unknown_keys(wire, _PURCHASE_LINE_KEYS, "PurchaseLine", "purchase")
		item = ErpnextItemRef.from_wire(
			_require_object(wire["erpnextItemRef"], "PurchaseLine.erpnextItemRef")
		)
		return cls(
			line_ref=_non_empty_str(wire["lineRef"], "PurchaseLine.lineRef"),
			item_code=item.name,
			quantity=_purchase_quantity(wire["quantity"], "PurchaseLine"),
			unit=_bounded_str(wire["unit"], "PurchaseLine.unit", 140),
			unit_cost=_non_negative_amount(wire, "unitCost", "PurchaseLine"),
		)


@dataclass(frozen=True)
class PurchaseReceiptPosting:
	"""012 ``PurchaseReceiptPosting`` — goods received into one store, posted as one Purchase Receipt."""

	receipt_ref: str
	store_id: str
	supplier: PurchaseSupplier
	recorded_at: str
	supplier_delivery_note: str | None
	currency_code: str
	warehouse: str
	lines: tuple[PurchaseLine, ...]

	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> PurchaseReceiptPosting:
		wire = _require_object(wire, "PurchaseReceiptPosting")
		_reject_unknown_keys(wire, _PURCHASE_RECEIPT_KEYS, "PurchaseReceiptPosting", "purchase")
		warehouse = _parse_warehouse_ref(wire["warehouseRef"], "PurchaseReceiptPosting.warehouseRef")
		return cls(
			receipt_ref=_non_empty_str(wire["receiptRef"], "PurchaseReceiptPosting.receiptRef"),
			store_id=_non_empty_str(wire["storeId"], "PurchaseReceiptPosting.storeId"),
			supplier=PurchaseSupplier.from_wire(wire["supplier"]),  # type: ignore[arg-type]
			recorded_at=_non_empty_str(wire["recordedAt"], "PurchaseReceiptPosting.recordedAt"),
			supplier_delivery_note=_optional_text(
				wire, "supplierDeliveryNote", "PurchaseReceiptPosting", 140
			),
			currency_code=_currency(wire["currencyCode"], "PurchaseReceiptPosting"),
			warehouse=warehouse["name"],  # type: ignore[index]
			lines=_purchase_rows(wire["lines"], "PurchaseReceiptPosting.lines", PurchaseLine.from_wire),
		)


@dataclass(frozen=True)
class PurchaseInvoiceLine:
	"""012 ``PurchaseInvoiceLine`` — one billed quantity; ``receipt_line_ref`` names its receipt line (basis receipts)."""

	line_ref: str
	receipt_line_ref: str | None
	item_code: str
	quantity: str
	unit: str
	unit_cost: str

	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> PurchaseInvoiceLine:
		wire = _require_object(wire, "PurchaseInvoiceLine")
		_reject_unknown_keys(wire, _PURCHASE_INVOICE_LINE_KEYS, "PurchaseInvoiceLine", "purchase")
		item = ErpnextItemRef.from_wire(
			_require_object(wire["erpnextItemRef"], "PurchaseInvoiceLine.erpnextItemRef")
		)
		receipt_line = wire.get("receiptLineRef")
		if receipt_line is not None and (not isinstance(receipt_line, str) or not receipt_line):
			raise ValueError("PurchaseInvoiceLine.receiptLineRef must be a non-empty string or null")
		return cls(
			line_ref=_non_empty_str(wire["lineRef"], "PurchaseInvoiceLine.lineRef"),
			receipt_line_ref=receipt_line,  # type: ignore[arg-type]
			item_code=item.name,
			quantity=_purchase_quantity(wire["quantity"], "PurchaseInvoiceLine"),
			unit=_bounded_str(wire["unit"], "PurchaseInvoiceLine.unit", 140),
			unit_cost=_non_negative_amount(wire, "unitCost", "PurchaseInvoiceLine"),
		)


@dataclass(frozen=True)
class PurchaseInvoicePosting:
	"""012 ``PurchaseInvoicePosting`` — one supplier invoice, posted as one Purchase Invoice.

	``basis`` ``receipts`` bills the named receipts (every line names its receipt line, no warehouse); ``direct``
	receives and bills in one document (a warehouse, no receipts, no receipt lines). Any other mix is refused.
	"""

	invoice_ref: str
	basis: str
	supplier: PurchaseSupplier
	supplier_invoice_number: str
	due_date: str
	recorded_at: str
	currency_code: str
	vat_applies: bool
	supplier_total: str
	against_receipts: tuple[str, ...]
	warehouse: str | None
	lines: tuple[PurchaseInvoiceLine, ...]
	# RTV-127: set when the invoice bills a receipt from before the books start, which ERPNext never had.
	supplier_invoice_date: str | None = None

	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> PurchaseInvoicePosting:
		wire = _require_object(wire, "PurchaseInvoicePosting")
		_reject_unknown_keys(wire, _PURCHASE_INVOICE_KEYS, "PurchaseInvoicePosting", "purchase")
		basis = wire["basis"]
		if basis not in ("receipts", "direct"):
			raise ValueError(f"PurchaseInvoicePosting.basis must be receipts or direct, got {basis!r}")
		vat_applies = wire["vatApplies"]
		if not isinstance(vat_applies, bool):
			raise ValueError("PurchaseInvoicePosting.vatApplies must be a boolean")
		raw_receipts = wire.get("againstReceipts")
		receipts: tuple[str, ...] = ()
		if raw_receipts is not None:
			if not isinstance(raw_receipts, list) or len(raw_receipts) > 50:
				raise ValueError("PurchaseInvoicePosting.againstReceipts must be a list of at most 50 ids")
			receipts = tuple(
				_bounded_str(r, "PurchaseInvoicePosting.againstReceipts[]", 200) for r in raw_receipts
			)
			if len(set(receipts)) != len(receipts):
				raise ValueError("PurchaseInvoicePosting.againstReceipts must not repeat a receipt")
		raw_warehouse = wire.get("warehouseRef")
		warehouse = (
			None
			if raw_warehouse is None
			else _parse_warehouse_ref(raw_warehouse, "PurchaseInvoicePosting.warehouseRef")["name"]  # type: ignore[index]
		)
		lines = _purchase_rows(wire["lines"], "PurchaseInvoicePosting.lines", PurchaseInvoiceLine.from_wire)
		posting = cls(
			invoice_ref=_non_empty_str(wire["invoiceRef"], "PurchaseInvoicePosting.invoiceRef"),
			basis=basis,  # type: ignore[arg-type]
			supplier=PurchaseSupplier.from_wire(wire["supplier"]),  # type: ignore[arg-type]
			supplier_invoice_number=_bounded_str(
				wire["supplierInvoiceNumber"], "PurchaseInvoicePosting.supplierInvoiceNumber", 140
			),
			due_date=_non_empty_str(wire["dueDate"], "PurchaseInvoicePosting.dueDate"),
			recorded_at=_non_empty_str(wire["recordedAt"], "PurchaseInvoicePosting.recordedAt"),
			currency_code=_currency(wire["currencyCode"], "PurchaseInvoicePosting"),
			vat_applies=vat_applies,
			supplier_total=_non_negative_amount(wire, "supplierTotal", "PurchaseInvoicePosting"),
			against_receipts=receipts,
			warehouse=warehouse,
			lines=lines,
			supplier_invoice_date=(
				None
				if wire.get("supplierInvoiceDate") is None
				else _calendar_date(wire["supplierInvoiceDate"], "PurchaseInvoicePosting.supplierInvoiceDate")
			),
		)
		posting._check_basis()
		return posting

	def _check_basis(self) -> None:
		if self.basis == "receipts":
			# RTV-127: a receipt from before the books start is not named, and neither are its lines.
			older = self.supplier_invoice_date is not None
			unnamed = any(line.receipt_line_ref is None for line in self.lines)
			if (not self.against_receipts and not older) or self.warehouse is not None:
				raise ValueError("a receipts-basis invoice names its receipts and carries no warehouseRef")
			if unnamed and not older:
				raise ValueError("every line of a receipts-basis invoice names its receiptLineRef")
		elif (
			self.supplier_invoice_date is not None
			or self.against_receipts
			or self.warehouse is None
			or any(line.receipt_line_ref is not None for line in self.lines)
		):
			raise ValueError("a direct invoice carries a warehouseRef and no receipts or receipt lines")


@dataclass(frozen=True)
class SupplierPaymentAllocation:
	"""012 ``SupplierPaymentAllocation`` — the part of a payment allocated to one posted supplier invoice."""

	invoice_external_id: str
	amount: str

	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> SupplierPaymentAllocation:
		wire = _require_object(wire, "SupplierPaymentAllocation")
		_reject_unknown_keys(wire, _SUPPLIER_PAYMENT_ALLOCATION_KEYS, "SupplierPaymentAllocation", "purchase")
		return cls(
			invoice_external_id=_bounded_str(
				wire["invoiceExternalId"], "SupplierPaymentAllocation.invoiceExternalId", 200
			),
			amount=_positive_amount(wire, "amount", "SupplierPaymentAllocation"),
		)


@dataclass(frozen=True)
class SupplierPaymentCredit:
	"""012 ``SupplierPaymentCredit`` (RTV-42) — the part of one supplier return's credit a payment uses."""

	return_external_id: str
	amount: str

	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> SupplierPaymentCredit:
		wire = _require_object(wire, "SupplierPaymentCredit")
		_reject_unknown_keys(wire, _SUPPLIER_PAYMENT_CREDIT_KEYS, "SupplierPaymentCredit", "purchase")
		return cls(
			return_external_id=_bounded_str(
				wire["returnExternalId"], "SupplierPaymentCredit.returnExternalId", 200
			),
			amount=_positive_amount(wire, "amount", "SupplierPaymentCredit"),
		)


@dataclass(frozen=True)
class SupplierPaymentPosting:
	"""012 ``SupplierPaymentPosting`` — one payment to a supplier, posted as one Payment Entry (Pay).

	``cash`` pays from the store's cash account and names the store; ``bank_transfer`` pays from the Company's
	default bank account and names none. The allocations less the ``credits`` (RTV-42: unused credit of earlier
	returns, left out when there is none) must sum exactly to ``amount``, the money paid.
	"""

	payment_ref: str
	supplier: PurchaseSupplier
	method: str
	store_id: str | None
	reference: str | None
	recorded_at: str
	currency_code: str
	amount: str
	allocations: tuple[SupplierPaymentAllocation, ...]
	credits: tuple[SupplierPaymentCredit, ...] = ()

	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> SupplierPaymentPosting:
		wire = _require_object(wire, "SupplierPaymentPosting")
		_reject_unknown_keys(wire, _SUPPLIER_PAYMENT_KEYS, "SupplierPaymentPosting", "purchase")
		method = wire["method"]
		if method not in ("cash", "bank_transfer"):
			raise ValueError(f"SupplierPaymentPosting.method must be cash or bank_transfer, got {method!r}")
		store_id = wire.get("storeId")
		if store_id is not None and (not isinstance(store_id, str) or not store_id):
			raise ValueError("SupplierPaymentPosting.storeId must be a non-empty string or null")
		if (method == "cash") != (store_id is not None):
			raise ValueError("a cash payment names its storeId; a bank_transfer names none")
		amount = _positive_amount(wire, "amount", "SupplierPaymentPosting")
		allocations = _purchase_rows(
			wire["allocations"],
			"SupplierPaymentPosting.allocations",
			SupplierPaymentAllocation.from_wire,
			limit=50,
		)
		credits: tuple[SupplierPaymentCredit, ...] = ()
		if "credits" in wire:
			credits = _purchase_rows(
				wire.get("credits"),
				"SupplierPaymentPosting.credits",
				SupplierPaymentCredit.from_wire,
				limit=50,
			)
		used = sum(Decimal(credit.amount) for credit in credits)
		if sum(Decimal(a.amount) for a in allocations) - used != Decimal(amount):
			raise ValueError("SupplierPaymentPosting.allocations less credits must sum exactly to amount")
		if len({credit.return_external_id for credit in credits}) != len(credits):
			raise ValueError("SupplierPaymentPosting.credits must not repeat a return")
		if len({a.invoice_external_id for a in allocations}) != len(allocations):
			raise ValueError("SupplierPaymentPosting.allocations must not repeat an invoice")
		return cls(
			payment_ref=_non_empty_str(wire["paymentRef"], "SupplierPaymentPosting.paymentRef"),
			supplier=PurchaseSupplier.from_wire(wire["supplier"]),  # type: ignore[arg-type]
			method=method,  # type: ignore[arg-type]
			store_id=store_id,  # type: ignore[arg-type]
			reference=_optional_text(wire, "reference", "SupplierPaymentPosting", 140),
			recorded_at=_non_empty_str(wire["recordedAt"], "SupplierPaymentPosting.recordedAt"),
			currency_code=_currency(wire["currencyCode"], "SupplierPaymentPosting"),
			amount=amount,
			allocations=allocations,
			credits=credits,
		)


@dataclass(frozen=True)
class PurchaseReturnLine:
	"""012 ``PurchaseReturnLine`` — one returned magnitude of a receipt line (posted negative)."""

	line_ref: str
	receipt_line_ref: str
	item_code: str
	quantity: str
	unit: str

	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> PurchaseReturnLine:
		wire = _require_object(wire, "PurchaseReturnLine")
		_reject_unknown_keys(wire, _PURCHASE_RETURN_LINE_KEYS, "PurchaseReturnLine", "purchase")
		item = ErpnextItemRef.from_wire(
			_require_object(wire["erpnextItemRef"], "PurchaseReturnLine.erpnextItemRef")
		)
		return cls(
			line_ref=_non_empty_str(wire["lineRef"], "PurchaseReturnLine.lineRef"),
			receipt_line_ref=_non_empty_str(wire["receiptLineRef"], "PurchaseReturnLine.receiptLineRef"),
			item_code=item.name,
			quantity=_purchase_quantity(wire["quantity"], "PurchaseReturnLine"),
			unit=_bounded_str(wire["unit"], "PurchaseReturnLine.unit", 140),
		)


@dataclass(frozen=True)
class PurchaseReturnPosting:
	"""012 ``PurchaseReturnPosting`` — goods returned to their supplier: a Purchase Receipt return, plus a debit
	note against the invoice when the receipt was billed (``invoice_external_id``)."""

	return_ref: str
	store_id: str
	supplier: PurchaseSupplier
	recorded_at: str
	reason: str
	receipt_external_id: str
	invoice_external_id: str | None
	warehouse: str
	lines: tuple[PurchaseReturnLine, ...]

	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> PurchaseReturnPosting:
		wire = _require_object(wire, "PurchaseReturnPosting")
		_reject_unknown_keys(wire, _PURCHASE_RETURN_KEYS, "PurchaseReturnPosting", "purchase")
		reason = wire["reason"]
		if reason not in ("damaged", "expired", "wrong_item", "excess", "recall", "other"):
			raise ValueError(f"PurchaseReturnPosting.reason is not a known reason: {reason!r}")
		invoice = wire.get("invoiceExternalId")
		if invoice is not None:
			invoice = _bounded_str(invoice, "PurchaseReturnPosting.invoiceExternalId", 200)
		warehouse = _parse_warehouse_ref(wire["warehouseRef"], "PurchaseReturnPosting.warehouseRef")
		return cls(
			return_ref=_non_empty_str(wire["returnRef"], "PurchaseReturnPosting.returnRef"),
			store_id=_non_empty_str(wire["storeId"], "PurchaseReturnPosting.storeId"),
			supplier=PurchaseSupplier.from_wire(wire["supplier"]),  # type: ignore[arg-type]
			recorded_at=_non_empty_str(wire["recordedAt"], "PurchaseReturnPosting.recordedAt"),
			reason=reason,  # type: ignore[arg-type]
			receipt_external_id=_bounded_str(
				wire["receiptExternalId"], "PurchaseReturnPosting.receiptExternalId", 200
			),
			invoice_external_id=invoice,
			warehouse=warehouse["name"],  # type: ignore[index]
			lines=_purchase_rows(wire["lines"], "PurchaseReturnPosting.lines", PurchaseReturnLine.from_wire),
		)


# RT-1703 (posting feed 1.21.0-draft): the opening balance kinds reserved by RT-1701 and adopted here.
_OPENING_STOCK_MAX_ROWS = 500
_OPENING_UUID_RE = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_OPENING_STOCK_KEYS = (
	"batchRef",
	"partRef",
	"partIndex",
	"partCount",
	"storeId",
	"warehouseRef",
	"currencyCode",
	"requireEmptyBooks",
	"lines",
)
_OPENING_STOCK_LINE_KEYS = ("lineRef", "erpnextItemRef", "quantity", "unit", "valuationRate")
_OPENING_LEDGER_KEYS = (
	"batchRef",
	"currencyCode",
	"requireEmptyBooks",
	"stockParts",
	"receivables",
	"payables",
	"journalLines",
	"accountant",
	"receivedNotBilled",
)
_OPENING_INVOICE_KEYS = (
	"rowRef",
	"partyRef",
	"partyName",
	"legacyInvoiceNumber",
	"postingDate",
	"dueDate",
	"outstandingAmount",
	"purchaseInvoiceRef",
)
_OPENING_JOURNAL_KEYS = ("lineRef", "accountRef", "debit", "credit")
_OPENING_ACCOUNTANT_KEYS = ("name", "signedOn", "fileSha256")


def _calendar_date(raw: object, where: str) -> str:
	if not isinstance(raw, str) or not _CALENDAR_DATE_RE.fullmatch(raw):
		raise ValueError(f"{where} must be a calendar date (YYYY-MM-DD), got {raw!r}")
	date.fromisoformat(raw)
	return raw


def _bounded_list(raw: object, where: str, limit: int, parse, *, minimum: int = 0) -> tuple:  # type: ignore[no-untyped-def]
	if not isinstance(raw, list) or not minimum <= len(raw) <= limit:
		raise ValueError(f"{where} must hold {minimum}..{limit} entries")
	return _parse_list(raw, where, parse)


@dataclass(frozen=True)
class OpeningStockLine:
	"""012 ``OpeningStockLine`` — a counted quantity on hand at the cutover, at the merchant's declared unit cost."""

	line_ref: str
	item_code: str
	quantity: str
	unit: str
	valuation_rate: str

	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> OpeningStockLine:
		wire = _require_object(wire, "OpeningStockLine")
		_reject_unknown_keys(wire, _OPENING_STOCK_LINE_KEYS, "OpeningStockLine", "opening")
		item = ErpnextItemRef.from_wire(
			_require_object(wire["erpnextItemRef"], "OpeningStockLine.erpnextItemRef")
		)
		return cls(
			line_ref=_non_empty_str(wire["lineRef"], "OpeningStockLine.lineRef"),
			item_code=item.name,
			quantity=_purchase_quantity(wire["quantity"], "OpeningStockLine"),
			unit=_bounded_str(wire["unit"], "OpeningStockLine.unit", 140),
			valuation_rate=_non_negative_amount(wire, "valuationRate", "OpeningStockLine"),
		)


@dataclass(frozen=True)
class OpeningStockPosting:
	"""012 ``OpeningStockPosting`` — one warehouse part of an opening batch: one Stock Reconciliation (Opening Stock)."""

	batch_ref: str
	part_ref: str
	part_index: int
	part_count: int
	store_id: str
	warehouse: str
	currency_code: str
	lines: tuple[OpeningStockLine, ...]
	require_empty_books: bool = False

	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> OpeningStockPosting:
		wire = _require_object(wire, "OpeningStockPosting")
		_reject_unknown_keys(wire, _OPENING_STOCK_KEYS, "OpeningStockPosting", "opening")
		warehouse = _parse_warehouse_ref(wire["warehouseRef"], "OpeningStockPosting.warehouseRef")
		return cls(
			batch_ref=_non_empty_str(wire["batchRef"], "OpeningStockPosting.batchRef"),
			part_ref=_non_empty_str(wire["partRef"], "OpeningStockPosting.partRef"),
			part_index=_positive_int(wire["partIndex"], "OpeningStockPosting.partIndex"),
			part_count=_positive_int(wire["partCount"], "OpeningStockPosting.partCount"),
			store_id=_non_empty_str(wire["storeId"], "OpeningStockPosting.storeId"),
			warehouse=warehouse["name"],  # type: ignore[index]
			currency_code=_currency(wire["currencyCode"], "OpeningStockPosting"),
			lines=_purchase_rows(
				wire["lines"],
				"OpeningStockPosting.lines",
				OpeningStockLine.from_wire,
				_OPENING_STOCK_MAX_ROWS,
			),
			require_empty_books=_require_empty_books(wire, "OpeningStockPosting"),
		)


@dataclass(frozen=True)
class OpeningInvoiceRow:
	"""012 ``OpeningInvoiceRow`` — one open customer or supplier invoice of the previous books."""

	row_ref: str
	party_ref: str
	party_name: str
	legacy_invoice_number: str
	posting_date: str
	due_date: str
	outstanding_amount: str
	# RTV-127, payables only: the Retail Tower invoice this debt is what is left of.
	purchase_invoice_ref: str | None = None

	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> OpeningInvoiceRow:
		wire = _require_object(wire, "OpeningInvoiceRow")
		_reject_unknown_keys(wire, _OPENING_INVOICE_KEYS, "OpeningInvoiceRow", "opening")
		return cls(
			row_ref=_non_empty_str(wire["rowRef"], "OpeningInvoiceRow.rowRef"),
			party_ref=_non_empty_str(wire["partyRef"], "OpeningInvoiceRow.partyRef"),
			party_name=_bounded_str(wire["partyName"], "OpeningInvoiceRow.partyName", 140),
			legacy_invoice_number=_bounded_str(
				wire["legacyInvoiceNumber"], "OpeningInvoiceRow.legacyInvoiceNumber", 140
			),
			posting_date=_calendar_date(wire["postingDate"], "OpeningInvoiceRow.postingDate"),
			due_date=_calendar_date(wire["dueDate"], "OpeningInvoiceRow.dueDate"),
			outstanding_amount=_positive_amount(wire, "outstandingAmount", "OpeningInvoiceRow"),
			purchase_invoice_ref=(
				None
				if wire.get("purchaseInvoiceRef") is None
				else _non_empty_str(wire["purchaseInvoiceRef"], "OpeningInvoiceRow.purchaseInvoiceRef")
			),
		)


@dataclass(frozen=True)
class OpeningJournalLine:
	"""012 ``OpeningJournalLine`` — one residual opening balance; exactly one of debit and credit is above zero."""

	line_ref: str
	account: str
	debit: str
	credit: str

	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> OpeningJournalLine:
		wire = _require_object(wire, "OpeningJournalLine")
		_reject_unknown_keys(wire, _OPENING_JOURNAL_KEYS, "OpeningJournalLine", "opening")
		debit = _non_negative_amount(wire, "debit", "OpeningJournalLine")
		credit = _non_negative_amount(wire, "credit", "OpeningJournalLine")
		if (Decimal(debit) > 0) == (Decimal(credit) > 0) or "0" not in (debit, credit):
			raise ValueError(
				'OpeningJournalLine must carry exactly one of debit and credit above zero, the other "0"'
			)
		return cls(
			line_ref=_non_empty_str(wire["lineRef"], "OpeningJournalLine.lineRef"),
			account=_bounded_str(wire["accountRef"], "OpeningJournalLine.accountRef", 140),
			debit=debit,
			credit=credit,
		)


@dataclass(frozen=True)
class OpeningAccountantSignOff:
	"""012 ``OpeningAccountantSignOff`` — who signed the opening balance sheet and the digest of the signed file."""

	name: str
	signed_on: str
	file_sha256: str

	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> OpeningAccountantSignOff:
		wire = _require_object(wire, "OpeningAccountantSignOff")
		_reject_unknown_keys(wire, _OPENING_ACCOUNTANT_KEYS, "OpeningAccountantSignOff", "opening")
		digest = wire["fileSha256"]
		if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
			raise ValueError("OpeningAccountantSignOff.fileSha256 must be 64 lowercase hex characters")
		return cls(
			name=_bounded_str(wire["name"], "OpeningAccountantSignOff.name", 140),
			signed_on=_calendar_date(wire["signedOn"], "OpeningAccountantSignOff.signedOn"),
			file_sha256=digest,
		)


def _require_empty_books(wire: Mapping[str, object], name: str) -> bool:
	"""RTV-92: ``true`` or left out. Anything else is refused, so the check is never skipped by a misreading."""
	if "requireEmptyBooks" not in wire:
		return False
	if wire["requireEmptyBooks"] is not True:
		raise ValueError(f"{name}.requireEmptyBooks must be true or left out")
	return True


def _stock_part_key(raw: object) -> str:
	if not isinstance(raw, str) or not re.fullmatch(rf"opening_stock:{_OPENING_UUID_RE}", raw):
		raise ValueError(f"OpeningLedgerPosting.stockParts entries must be opening_stock:<uuid>, got {raw!r}")
	return raw


@dataclass(frozen=True)
class OpeningLedgerPosting:
	"""012 ``OpeningLedgerPosting`` — the non-stock opening balances of a batch, after every stock part."""

	batch_ref: str
	currency_code: str
	stock_parts: tuple[str, ...]
	receivables: tuple[OpeningInvoiceRow, ...]
	payables: tuple[OpeningInvoiceRow, ...]
	journal_lines: tuple[OpeningJournalLine, ...]
	accountant: OpeningAccountantSignOff
	require_empty_books: bool = False
	# RTV-127: the receipts from before the books start that are not billed yet.
	received_not_billed: str | None = None

	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> OpeningLedgerPosting:
		wire = _require_object(wire, "OpeningLedgerPosting")
		_reject_unknown_keys(wire, _OPENING_LEDGER_KEYS, "OpeningLedgerPosting", "opening")
		parts = _bounded_list(wire["stockParts"], "OpeningLedgerPosting.stockParts", 2000, _stock_part_key)
		if len(set(parts)) != len(parts):
			raise ValueError("OpeningLedgerPosting.stockParts entries must be unique")
		where = "OpeningLedgerPosting"
		return cls(
			batch_ref=_non_empty_str(wire["batchRef"], f"{where}.batchRef"),
			currency_code=_currency(wire["currencyCode"], where),
			stock_parts=parts,
			receivables=_bounded_list(
				wire["receivables"], f"{where}.receivables", 1000, OpeningInvoiceRow.from_wire
			),
			payables=_bounded_list(wire["payables"], f"{where}.payables", 1000, OpeningInvoiceRow.from_wire),
			journal_lines=_bounded_list(
				wire["journalLines"], f"{where}.journalLines", 500, OpeningJournalLine.from_wire
			),
			accountant=OpeningAccountantSignOff.from_wire(wire["accountant"]),  # type: ignore[arg-type]
			require_empty_books=_require_empty_books(wire, where),
			received_not_billed=(
				None
				if wire.get("receivedNotBilled") is None
				else _positive_amount(wire, "receivedNotBilled", where)
			),
		)


# RTV-111 (posting feed 1.24.0-draft): one drawer cash fact of a shift.
DRAWER_CASH_FACTS: frozenset[str] = frozenset({"movement", "variance"})
DRAWER_CASH_DIRECTIONS: frozenset[str] = frozenset({"in", "out"})
DRAWER_CASH_REASONS: frozenset[str] = frozenset({"bank_drop", "float_top_up", "petty_expense", "other"})
_DRAWER_CASH_KEYS = (
	"fact",
	"shiftRef",
	"movementRef",
	"storeId",
	"direction",
	"reasonCode",
	"amount",
	"currencyCode",
	"occurredAt",
	"dateCorrected",
)


def _one_of(raw: object, allowed: frozenset[str], where: str) -> str:
	if not isinstance(raw, str) or raw not in allowed:
		raise ValueError(f"{where} must be one of {sorted(allowed)}, got {raw!r}")
	return raw


def _uuid(raw: object, where: str) -> str:
	if not isinstance(raw, str) or not re.fullmatch(_OPENING_UUID_RE, raw):
		raise ValueError(f"{where} must be a lower-case UUID, got {raw!r}")
	return raw


@dataclass(frozen=True)
class DrawerCashPosting:
	"""012 ``DrawerCashPosting``: cash put in or taken out during a shift, or the count's difference at close.

	``movement_ref`` and ``reason_code`` are set for a movement and None for a variance. ``occurred_at`` is evidence
	only: the entry is dated on the work item's ``businessDate``, which is another day when ``date_corrected``."""

	fact: str
	shift_ref: str
	store_id: str
	direction: str
	amount: str
	currency_code: str
	occurred_at: str
	movement_ref: str | None = None
	reason_code: str | None = None
	date_corrected: bool = False

	@classmethod
	def from_wire(cls, wire: object) -> DrawerCashPosting:
		wire = _require_object(wire, "DrawerCashPosting")
		_reject_unknown_keys(wire, _DRAWER_CASH_KEYS, "DrawerCashPosting", "drawer cash")
		fact = _one_of(wire["fact"], DRAWER_CASH_FACTS, "DrawerCashPosting.fact")
		movement_ref, reason_code = None, None
		if fact == "movement":
			movement_ref = _uuid(wire.get("movementRef"), "DrawerCashPosting.movementRef")
			reason_code = _one_of(wire.get("reasonCode"), DRAWER_CASH_REASONS, "DrawerCashPosting.reasonCode")
		elif "movementRef" in wire or "reasonCode" in wire:
			raise ValueError("a variance carries no movementRef and no reasonCode")
		occurred_at = wire["occurredAt"]
		if not isinstance(occurred_at, str) or not _RFC3339_DATE_TIME_RE.match(occurred_at):
			raise ValueError(f"DrawerCashPosting.occurredAt must be a date-time, got {occurred_at!r}")
		date_corrected = wire.get("dateCorrected", False)
		if not isinstance(date_corrected, bool):
			raise ValueError(f"DrawerCashPosting.dateCorrected must be a boolean, got {date_corrected!r}")
		return cls(
			fact=fact,
			shift_ref=_uuid(wire["shiftRef"], "DrawerCashPosting.shiftRef"),
			store_id=_uuid(wire["storeId"], "DrawerCashPosting.storeId"),
			direction=_one_of(wire["direction"], DRAWER_CASH_DIRECTIONS, "DrawerCashPosting.direction"),
			amount=_positive_amount(wire, "amount", "DrawerCashPosting"),
			currency_code=_currency(wire["currencyCode"], "DrawerCashPosting.currencyCode"),
			occurred_at=occurred_at,
			movement_ref=movement_ref,
			reason_code=reason_code,
			date_corrected=date_corrected,
		)


_WRITE_OFF_KEYS = (
	"movementRef",
	"storeId",
	"erpnextItemRef",
	"warehouseRef",
	"quantity",
	"unit",
	"postingDatetime",
)


def _doc_name(raw: object, doctype: str, where: str) -> str:
	wire = _require_object(raw, where)
	_reject_unknown_keys(wire, ("doctype", "name"), where, "reference")
	if wire.get("doctype") != doctype:
		raise ValueError(f"{where}.doctype must be {doctype!r}, got {wire.get('doctype')!r}")
	return _non_empty_str(wire.get("name"), f"{where}.name")


@dataclass(frozen=True)
class StockWriteOffPosting:
	"""012 ``StockWriteOffPosting``: one hand movement that lowers stock. ``quantity`` is what left, always positive."""

	movement_ref: str
	store_id: str
	item_code: str
	warehouse: str
	quantity: str
	unit: str
	posting_datetime: str

	@classmethod
	def from_wire(cls, wire: object) -> StockWriteOffPosting:
		wire = _require_object(wire, "StockWriteOffPosting")
		_reject_unknown_keys(wire, _WRITE_OFF_KEYS, "StockWriteOffPosting", "stock write-off")
		posting_datetime = wire["postingDatetime"]
		if not isinstance(posting_datetime, str) or not _RFC3339_DATE_TIME_RE.match(posting_datetime):
			raise ValueError(
				f"StockWriteOffPosting.postingDatetime must be a date-time, got {posting_datetime!r}"
			)
		return cls(
			movement_ref=_uuid(wire["movementRef"], "StockWriteOffPosting.movementRef"),
			store_id=_uuid(wire["storeId"], "StockWriteOffPosting.storeId"),
			item_code=_doc_name(wire["erpnextItemRef"], "Item", "StockWriteOffPosting.erpnextItemRef"),
			warehouse=_doc_name(wire["warehouseRef"], "Warehouse", "StockWriteOffPosting.warehouseRef"),
			quantity=_positive_amount(wire, "quantity", "StockWriteOffPosting"),
			unit=_non_empty_str(wire["unit"], "StockWriteOffPosting.unit"),
			posting_datetime=posting_datetime,
		)


@dataclass(frozen=True)
class CountRefusal:
	"""012 ``CountRefusal`` — a typed refusal that rides an existing ack category."""

	code: str
	ack_category: str
	message: str
	line_seq: int | None = None

	def to_wire(self) -> dict[str, object]:
		wire: dict[str, object] = {
			"code": self.code,
			"ackCategory": self.ack_category,
			"message": self.message,
		}
		if self.line_seq is not None:
			wire["lineSeq"] = self.line_seq
		return wire


@dataclass(frozen=True)
class CountLineOutcome:
	"""012 ``CountLineOutcome`` — what the Connector verified (or refused) for one counted line."""

	line_seq: int
	result: str
	verified_qty_after: str | None = None
	refusal: CountRefusal | None = None

	def to_wire(self) -> dict[str, object]:
		return {
			"lineSeq": self.line_seq,
			"result": self.result,
			"verifiedQtyAfter": self.verified_qty_after,
			"refusal": None if self.refusal is None else self.refusal.to_wire(),
		}


# The body a kind carries (``sale`` for the two Retail sale kinds). Every body is exclusive to its kind.
_BODY_OF_KIND = {
	"inventory_count": "count",
	"transfer_dispatch": "transfer",
	"transfer_receive": "receipt",
	"purchase_receipt": "purchaseReceipt",
	"purchase_invoice": "purchaseInvoice",
	"supplier_payment": "supplierPayment",
	"purchase_return": "purchaseReturn",
	"opening_stock": "openingStock",
	"opening_ledger": "openingLedger",
	"drawer_cash": "drawerCash",
	"stock_write_off": "stockWriteOff",
}
_BODY_PARSERS = {
	"count": lambda raw: CountPosting.from_wire(raw),
	"transfer": lambda raw: TransferDispatchPosting.from_wire(raw),
	"receipt": lambda raw: TransferReceivePosting.from_wire(raw),
	"purchaseReceipt": lambda raw: PurchaseReceiptPosting.from_wire(raw),
	"purchaseInvoice": lambda raw: PurchaseInvoicePosting.from_wire(raw),
	"supplierPayment": lambda raw: SupplierPaymentPosting.from_wire(raw),
	"purchaseReturn": lambda raw: PurchaseReturnPosting.from_wire(raw),
	"openingStock": lambda raw: OpeningStockPosting.from_wire(raw),
	"openingLedger": lambda raw: OpeningLedgerPosting.from_wire(raw),
	"drawerCash": lambda raw: DrawerCashPosting.from_wire(raw),
	"stockWriteOff": lambda raw: StockWriteOffPosting.from_wire(raw),
}


def _parse_bodies(kind: str, raw: Mapping[str, object]) -> dict[str, object]:
	"""The kind-specific shape rule (posting feed 1.21.0-draft): exactly one body, chosen by ``kind``.

	A sale or reversal item carries ``sale`` and no other body. Every other kind carries its own body (see
	``_BODY_OF_KIND``) and none of ``sale``, ``reversalOf`` or another body. Any other mix is a malformed item
	(ValueError), isolated and rejected per item like every unparseable line (re-P2b). Returns the parsed body by
	its wire name (empty for a sale or reversal).
	"""
	bodies = tuple(_BODY_PARSERS)
	own = _BODY_OF_KIND.get(kind)
	if own is None:
		if raw["sale"] is None or any(raw[k] is not None for k in bodies):
			raise ValueError(f"{kind} work item must carry sale and no other body")
		return {}
	foreign = [k for k in ("sale", "reversalOf", *bodies) if k != own and raw[k] is not None]
	if raw[own] is None or foreign:
		raise ValueError(f"{kind} work item must carry {own} and none of: sale, reversalOf, other bodies")
	return {own: _BODY_PARSERS[own](raw[own])}


@dataclass(frozen=True)
class PostingWorkItem:
	"""012 ``PostingWorkItem`` — one pending posting the connector must apply (O-1)."""

	work_item_ref: str
	kind: str
	source_system: str
	external_id: str
	payload_hash: str
	business_date: str
	# None only for an ``inventory_count`` / transfer item (RT-1422, RT-1514): its own body carries it instead.
	sale: Sale | None
	item_cursor: str
	reversal_of: ReversalRef | None = None
	count: CountPosting | None = None
	# RT-331: the frozen resolution version (012 1.6.0-draft); echoed on the ack. None before the freeze.
	resolution_version: int | None = None
	# RT-1514: the body of a ``transfer_dispatch`` / ``transfer_receive`` item (``sale`` is then None).
	transfer: TransferDispatchPosting | None = None
	receipt: TransferReceivePosting | None = None
	# RT-1692: the body of a purchase kind (``sale`` is then None).
	purchase_receipt: PurchaseReceiptPosting | None = None
	purchase_invoice: PurchaseInvoicePosting | None = None
	supplier_payment: SupplierPaymentPosting | None = None
	purchase_return: PurchaseReturnPosting | None = None
	# RT-1703: the body of an opening kind (``sale`` is then None).
	opening_stock: OpeningStockPosting | None = None
	opening_ledger: OpeningLedgerPosting | None = None
	# RTV-111: the body of a ``drawer_cash`` item (``sale`` is then None).
	drawer_cash: DrawerCashPosting | None = None
	# RTV-32: the body of a ``stock_write_off`` item (``sale`` is then None).
	stock_write_off: StockWriteOffPosting | None = None
	# RTV-70: the site's zone at a count's approval (1.23.0-draft); None from an older Backend-Core.
	site_timezone: str | None = None

	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> PostingWorkItem:
		kind = str(wire["kind"])
		if kind not in WORK_ITEM_KINDS:
			raise ValueError(f"kind must be one of {sorted(WORK_ITEM_KINDS)}, got {kind!r}")
		raw_reversal = wire.get("reversalOf")
		raw_sale = wire.get("sale")
		parsed = _parse_bodies(
			kind,
			{
				"sale": raw_sale,
				"reversalOf": raw_reversal,
				"count": wire.get("count"),
				"transfer": wire.get("transfer"),
				"receipt": wire.get("receipt"),
				"purchaseReceipt": wire.get("purchaseReceipt"),
				"purchaseInvoice": wire.get("purchaseInvoice"),
				"supplierPayment": wire.get("supplierPayment"),
				"purchaseReturn": wire.get("purchaseReturn"),
				"openingStock": wire.get("openingStock"),
				"openingLedger": wire.get("openingLedger"),
				"drawerCash": wire.get("drawerCash"),
				"stockWriteOff": wire.get("stockWriteOff"),
			},
		)
		sale = None if raw_sale is None else Sale.from_wire(raw_sale)  # type: ignore[arg-type]
		reversal_of = None if raw_reversal is None else ReversalRef.from_wire(raw_reversal)  # type: ignore[arg-type]
		if reversal_of is not None and sale is not None:
			_assert_return_lines_point_at_sale_lines(reversal_of, sale)
		return cls(
			work_item_ref=str(wire["workItemRef"]),
			kind=kind,
			source_system=str(wire["sourceSystem"]),
			external_id=str(wire["externalId"]),
			payload_hash=str(wire["payloadHash"]),
			business_date=str(wire["businessDate"]),
			sale=sale,
			item_cursor=str(wire["itemCursor"]),
			reversal_of=reversal_of,
			count=parsed.get("count"),  # type: ignore[arg-type]
			resolution_version=_parse_resolution_version(wire.get("resolutionVersion", _ABSENT)),
			transfer=parsed.get("transfer"),  # type: ignore[arg-type]
			receipt=parsed.get("receipt"),  # type: ignore[arg-type]
			purchase_receipt=parsed.get("purchaseReceipt"),  # type: ignore[arg-type]
			purchase_invoice=parsed.get("purchaseInvoice"),  # type: ignore[arg-type]
			supplier_payment=parsed.get("supplierPayment"),  # type: ignore[arg-type]
			purchase_return=parsed.get("purchaseReturn"),  # type: ignore[arg-type]
			opening_stock=parsed.get("openingStock"),  # type: ignore[arg-type]
			opening_ledger=parsed.get("openingLedger"),  # type: ignore[arg-type]
			drawer_cash=parsed.get("drawerCash"),  # type: ignore[arg-type]
			stock_write_off=parsed.get("stockWriteOff"),  # type: ignore[arg-type]
			site_timezone=_parse_site_timezone(wire.get("siteTimezone")),
		)

	@property
	def idempotency_key(self) -> tuple[str, str]:
		"""The 012 O-3 wire idempotency anchor for a FORWARD ``sale_post`` — ``(sourceSystem, externalId)``.

		FAIL-CLOSED for reversals (Connector #28): a reversal's top-level ``externalId`` is the
		ORIGINAL sale's id, so ``(sourceSystem, externalId)`` is the PRE-FIX buggy anchor — keying a
		reversal on it collides with the original sale's replay slot and silently echoes the original
		invoice (silent mis-success). Reversals MUST key via ``idempotency.key_for`` /
		``idempotency.provenance_id`` (which re-key on ``workItemRef``). This property therefore raises
		for any non-``sale_post`` kind rather than hand back the buggy anchor.
		"""
		if self.kind != "sale_post":
			raise ValueError(
				"idempotency_key is the forward sale_post anchor only; reversals must key via "
				"idempotency.key_for/provenance_id (see #28)"
			)
		return (self.source_system, self.external_id)


@dataclass(frozen=True)
class RejectionReason:
	"""012 ``RejectionReason`` — structured permanent-rejection reason (closed category set)."""

	category: str
	message: str

	def __post_init__(self) -> None:
		if self.category not in REJECTION_CATEGORIES:
			raise ValueError(
				f"category must be one of {sorted(REJECTION_CATEGORIES)} "
				f"(no new wire reason — FR-007), got {self.category!r}"
			)

	def to_wire(self) -> dict[str, str]:
		return {"category": self.category, "message": self.message}


@dataclass(frozen=True)
class OutcomeAckRequest:
	"""012 ``OutcomeAckRequest`` — the typed terminal outcome over ``connectorAckOutcome``."""

	outcome: str
	document_ref: ErpnextDocumentRef | None = None
	reason: RejectionReason | None = None
	# RT-331: echo of the work item's frozen resolution version (012 1.6.0-draft); None = omitted.
	resolution_version: int | None = None
	# RT-1422: per-line evidence of an ``inventory_count`` item; ``verified_noop`` requires it.
	lines: tuple[CountLineOutcome, ...] | None = None

	def __post_init__(self) -> None:
		if self.outcome not in OUTCOMES:
			raise ValueError(f"outcome must be one of {sorted(OUTCOMES)}, got {self.outcome!r}")
		if self.outcome == "verified_noop" and (self.document_ref is not None or not self.lines):
			raise ValueError("verified_noop carries no documentRef and requires per-line evidence")
		if self.outcome == "verified_noop" and any(
			line.result not in ("verified_noop", "rejected") for line in self.lines or ()
		):
			raise ValueError("verified_noop lines must be verified_noop or rejected, never adjusted")
		if self.lines is not None and not 1 <= len(self.lines) <= _COUNT_MAX_ROWS:
			raise ValueError(f"lines must hold 1..{_COUNT_MAX_ROWS} entries")
		if self.outcome in ("posted", "reconciliation_required") and self.document_ref is None:
			raise ValueError(f"{self.outcome} outcome requires a documentRef (012 OutcomeAckRequest)")
		if self.outcome in ("permanently_rejected", "reconciliation_required") and self.reason is None:
			raise ValueError(f"{self.outcome} outcome requires a reason (012)")

	@classmethod
	def posted(
		cls,
		document_ref: ErpnextDocumentRef,
		*,
		resolution_version: int | None = None,
		lines: tuple[CountLineOutcome, ...] | None = None,
	) -> OutcomeAckRequest:
		return cls(
			outcome="posted", document_ref=document_ref, resolution_version=resolution_version, lines=lines
		)

	@classmethod
	def verified_noop(
		cls, lines: tuple[CountLineOutcome, ...], *, resolution_version: int | None = None
	) -> OutcomeAckRequest:
		"""RT-1422 (``inventory_count`` only): ERP already holds every target; no document exists."""
		return cls(outcome="verified_noop", resolution_version=resolution_version, lines=lines)

	@classmethod
	def reconciliation_required(
		cls,
		document_ref: ErpnextDocumentRef,
		reason: RejectionReason,
		*,
		resolution_version: int | None = None,
	) -> OutcomeAckRequest:
		"""RT-331: an EXISTING ERP document does not match the work item's frozen resolution."""
		return cls(
			outcome="reconciliation_required",
			document_ref=document_ref,
			reason=reason,
			resolution_version=resolution_version,
		)

	# The version is echoed on EVERY outcome so Backend-Core can fence an attempt from a
	# superseded resolution (an operator re-resolved the intent meanwhile, RT-333).
	@classmethod
	def failed_transient(cls, *, resolution_version: int | None = None) -> OutcomeAckRequest:
		return cls(outcome="failed_transient", resolution_version=resolution_version)

	@classmethod
	def permanently_rejected(
		cls,
		reason: RejectionReason,
		*,
		resolution_version: int | None = None,
		lines: tuple[CountLineOutcome, ...] | None = None,
	) -> OutcomeAckRequest:
		return cls(
			outcome="permanently_rejected", reason=reason, resolution_version=resolution_version, lines=lines
		)

	def to_wire(self) -> dict[str, object]:
		wire: dict[str, object] = {"outcome": self.outcome}
		if self.document_ref is not None:
			wire["documentRef"] = self.document_ref.to_wire()
		if self.reason is not None:
			wire["reason"] = self.reason.to_wire()
		if self.resolution_version is not None:
			wire["resolutionVersion"] = self.resolution_version
		if self.lines is not None:
			wire["lines"] = [line.to_wire() for line in self.lines]
		return wire
