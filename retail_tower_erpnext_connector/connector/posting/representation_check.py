# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt
"""RT-378 (RT-283 F3, design B) — did ERPNext persist exactly what Retail Tower sent? (pure)

Retail Tower is the pricing authority (Pricing 656-659). ``ignore_pricing_rule`` and
``price_list_rate = rate`` (RT-377) ask ERPNext not to reprice; this module proves the outcome
(675-687). It compares the payload the Connector built with the Sales Invoice ERPNext holds:

* **per line**, paired by position (ERPNext keeps the row order it was given): Item, qty, UOM,
  rate, amount and warehouse, exactly; plus ``price_list_rate`` = the sent list price, exactly the
  discount Retail Tower sent (``discount_amount`` = the sent per-unit discount, 0 when none was sent;
  ``discount_percentage`` = 0) and no margin (empty ``margin_type``, ``margin_rate_or_amount`` = 0).
  An extra row (e.g. a free item) or a missing one is a mismatch. When the VAT row was sent, the line's
  ``item_tax_template`` too: ERPNext fills in or replaces it from the Item or Item Group, which changes
  the VAT inside an unchanged total. So is the VAT rate that applies to the line (RTV-134), on a replay too.
* **per document**: currency (ERPNext v15 holds it on the parent, not on Sales Invoice Item),
  customer and company (set explicitly in the payload: the site default for a sale, the original
  invoice's for a credit note); ``ignore_pricing_rule`` = 1 (RT-377); no tax row (D4: Retail Tower
  sends none while Egyptian VAT is deferred); and ``grand_total`` equal to the sum of the line
  amounts.

**Own discount** (RT-857, OD-28-13): a discounted line is sent as ``price_list_rate`` = unit price,
``discount_amount`` = per-unit discount and ``rate`` = net. That discount is accepted because the
Connector sent it, and only that one: any other list price, discount amount, any discount percentage
and any margin is still an ERP-derived adjustment. An undiscounted line is sent with ``price_list_rate``
= rate and no ``discount_amount``, so it is held to exactly what it was held to before.

**Old invoices on replay** (review finding 3): an invoice posted before RT-377 has
``ignore_pricing_rule`` = 0 (the builder never set it and ERPNext's default is 0). With
``legacy_allowed`` (replays only) such an invoice is held to the fields valid at any age (Item, qty,
UOM, rate, amount, warehouse, currency, customer, no tax row, grand total) and NOT to list price,
discount, margin or company, which Retail Tower did not send then. A fresh document must carry the flag.

A return or void keeps ERPNext's sign convention (negative qty and amount, positive rate), so the
payload and the document are compared as they are. Numbers compare as exact :class:`Decimal` built
from their string form (``"9.50"`` equals the float ``9.5``), never float arithmetic.

The glue decides what a mismatch means (D1): before submit it rolls back and rejects as
``validation``; after submit or on replay it acks ``reconciliation_required``. The Connector never
cancels or amends an ERP document (684). Every reason starts with ``representation:``.
This module imports NO frappe.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from itertools import chain

from .contracts import PostingWorkItem
from .vat_policy import CHARGE_TYPE as _VAT_CHARGE_TYPE
from .vat_policy import effective_rate, expected_tax_rows

PREFIX = "representation:"

# Expected fields a caller may exempt (they are then not compared). Commercial values never are.
EXEMPTABLE = frozenset({"warehouse", "uom", "customer", "company", "taxes"})

# Line fields that must be present and equal to what was sent.
_LINE_TEXT_FIELDS = ("item_code", "uom", "warehouse")
_LINE_NUMBER_FIELDS = ("qty", "rate", "amount")
# ERP-derived adjustments that must be zero (an unset value counts as zero). ``discount_amount`` is not
# one: it must equal the per-unit discount the Connector sent, 0 when none (RT-857, OD-28-13).
_ZERO_FIELDS = ("discount_percentage", "margin_rate_or_amount")


class RepresentationMismatch(Exception):
	"""ERPNext holds a commercial value Retail Tower did not send (message starts with ``representation:``)."""


@dataclass(frozen=True)
class ExpectedLine:
	"""One item line as Retail Tower sent it. ``None`` = exempt from the comparison.

	``price_list_rate`` ``None`` means the list price sent was the rate (RT-377); ``discount_amount`` is
	the per-unit discount the Connector itself sent (RT-857), ``"0"`` when it sent none.
	``item_tax_template`` is ``""`` when a VAT invoice's line was sent without one, and ``None`` (exempt)
	on an invoice without a tax row, where a template changes no amount.
	"""

	item_code: str
	qty: str
	uom: str | None
	rate: str
	amount: str
	warehouse: str | None
	price_list_rate: str | None = None
	discount_amount: str = "0"
	item_tax_template: str | None = None
	# RTV-134: the line's own tax rates as sent (ERPNext's ``item_tax_rate`` JSON; empty = the VAT row's rate).
	# Compared as the rate that applies to the VAT row's account. ``None`` = exempt.
	item_tax_rate: str | None = None


@dataclass(frozen=True)
class ExpectedInvoice:
	"""The commercial representation Retail Tower sent. ``customer`` / ``company`` ``None`` = exempt."""

	currency: str
	customer: str | None
	company: str | None
	lines: tuple[ExpectedLine, ...]
	# RT-1688: ``(charge_type, account_head, rate, included)`` of each tax row sent; ``()`` = none sent
	# (VAT switch off). ``None`` = exempt (replay): the document may then hold no tax row or exactly one
	# included On Net Total VAT row, the only shapes the Connector ever sends.
	taxes: tuple[tuple[str, str, str, bool], ...] | None = ()


@dataclass(frozen=True)
class PersistedInvoice:
	"""The commercial representation ERPNext holds: the document fields and one mapping per item row."""

	currency: object
	customer: object
	company: object
	ignore_pricing_rule: object
	grand_total: object
	tax_rows: int
	lines: tuple[Mapping[str, object], ...]
	taxes: tuple[tuple[str, str, str, bool], ...] = ()  # RT-1688: as ``ExpectedInvoice.taxes``


def expected_from_payload(
	payload: Mapping[str, object], *, exempt: frozenset[str] = frozenset()
) -> ExpectedInvoice:
	"""The representation in a built Sales Invoice payload; ``exempt`` fields are not compared.

	Raises :class:`RepresentationMismatch` when the payload carries no company (the site default is
	not configured, or the original invoice has none: fail closed) and :class:`ValueError` for an
	exemption outside :data:`EXEMPTABLE`.
	"""
	unknown = exempt - EXEMPTABLE
	if unknown:
		raise ValueError(f"cannot exempt {sorted(unknown)} from the representation check")
	company = None if "company" in exempt else payload.get("company")
	if not company and "company" not in exempt:
		raise RepresentationMismatch(f"{PREFIX} the expected company (site default) is not configured")
	taxes = None if "taxes" in exempt else expected_tax_rows(payload)
	return ExpectedInvoice(
		currency=str(payload["currency"]),
		customer=None if "customer" in exempt else str(payload["customer"]),
		company=str(company) if company else None,
		lines=tuple(_expected_line(item, exempt, vat=bool(taxes)) for item in payload["items"]),
		taxes=taxes,
	)


def _expected_line(item: Mapping[str, object], exempt: frozenset[str], *, vat: bool) -> ExpectedLine:
	return ExpectedLine(
		item_code=str(item["item_code"]),
		qty=str(item["qty"]),
		uom=None if "uom" in exempt else str(item["uom"]),
		rate=str(item["rate"]),
		amount=str(item["amount"]),
		warehouse=None if "warehouse" in exempt else str(item["warehouse"]),
		price_list_rate=str(item.get("price_list_rate", item["rate"])),
		discount_amount=str(item.get("discount_amount") or "0"),
		item_tax_template=str(item.get("item_tax_template") or "") if vat else None,
		item_tax_rate=str(item.get("item_tax_rate") or "") if vat else None,
	)


def with_line_tax_rates(expected: ExpectedInvoice, rates: Sequence[object]) -> ExpectedInvoice:
	"""RTV-134, for a replay: hold each line to its own tax rates (``None`` = not compared). The tax rows and the
	template name stay exempt: the switch and the template may have changed since the invoice was posted."""
	lines = tuple(
		replace(line, item_tax_rate=None if rate is None else str(rate))
		for line, rate in zip(expected.lines, rates, strict=True)
	)
	return replace(expected, lines=lines)


def persisted_from_doc(doc) -> PersistedInvoice:
	"""Read the representation from a Sales Invoice (a Frappe document or a mapping, both with ``get``)."""
	return PersistedInvoice(
		currency=doc.get("currency"),
		customer=doc.get("customer"),
		company=doc.get("company"),
		ignore_pricing_rule=doc.get("ignore_pricing_rule"),
		grand_total=doc.get("grand_total"),
		tax_rows=len(doc.get("taxes") or ()),
		lines=tuple(_row_values(row) for row in doc.get("items") or ()),
		taxes=expected_tax_rows(doc),
	)


def _row_values(row) -> dict[str, object]:
	fields = (
		*_LINE_TEXT_FIELDS,
		*_LINE_NUMBER_FIELDS,
		"price_list_rate",
		"discount_amount",
		"margin_type",
		"item_tax_template",
		"item_tax_rate",
		*_ZERO_FIELDS,
	)
	return {field: row.get(field) for field in fields}


def replay_exemptions(work_item: PostingWorkItem) -> frozenset[str]:
	"""The fields a replay does not compare against the rebuilt payload.

	The warehouse is RT-331's frozen-warehouse check (a void or return takes the original rows'
	warehouses). The frozen resolution carries no UOM, customer or company, and today's maps and site
	default may differ from the ones the invoice was posted with, so a replay relies on the
	insert-time check for them. A credit note is still held to its ORIGINAL invoice's company, which
	cannot change after submit.

	RT-1688: the tax rows are exempt too (the VAT switch may have changed since the invoice was
	posted); the document is still held to no tax row or the one included VAT row the Connector sends. The
	line's ``item_tax_template`` is exempt with them.

	RT-419: a payer-bearing sale keeps its ``customer`` compared. The frozen resolution carries the payer's
	``payerExternalRef``, which IS the Customer name, so the replay is held to exactly that debtor (a sale
	posted on the store's Customer, or another payer, is a mismatch) without reading any current map.
	"""
	if work_item.kind == "reversal":
		# RTV-112: a credit sale's credit note stays held to its payer's Customer.
		if work_item.sale.responsibilities:
			return frozenset({"warehouse", "uom", "taxes"})
		return frozenset({"warehouse", "uom", "customer", "taxes"})
	if work_item.sale.responsibilities:
		return frozenset({"warehouse", "uom", "company", "taxes"})
	return frozenset({"warehouse", "uom", "customer", "company", "taxes"})


def check_representation(
	expected: ExpectedInvoice, persisted: PersistedInvoice, *, legacy_allowed: bool = False
) -> str | None:
	"""``None`` when ERPNext holds exactly ``expected``, else the first mismatch reason.

	``legacy_allowed`` (replays only): an invoice without ``ignore_pricing_rule`` predates RT-377 and is
	held to the reduced field set. Otherwise a document without the flag is a mismatch.
	"""
	full = _number(persisted.ignore_pricing_rule or 0) == 1
	if not full and not legacy_allowed:
		return f"{PREFIX} document ignore_pricing_rule {persisted.ignore_pricing_rule!r} is not set (RT-377)"
	reason = _document_mismatch(expected, persisted, full) or _lines_mismatch(
		expected.lines, persisted.lines, full, persisted.taxes
	)
	return f"{PREFIX} {reason}" if reason else None


def _document_mismatch(expected: ExpectedInvoice, persisted: PersistedInvoice, full: bool) -> str | None:
	for field in ("currency", "customer", "company") if full else ("currency", "customer"):
		want = getattr(expected, field)
		if want is not None and _text(getattr(persisted, field)) != want:
			return f"document {field} {getattr(persisted, field)!r} is not the sent {want!r}"
	reason = _taxes_mismatch(expected.taxes, persisted)
	if reason:
		return reason
	line_total = sum((_number(line.amount) for line in expected.lines), Decimal(0))
	if _number(persisted.grand_total) != line_total:
		return f"document grand_total {persisted.grand_total!r} is not the line total {line_total}"
	return None


def _taxes_mismatch(
	expected: tuple[tuple[str, str, str, bool], ...] | None, persisted: PersistedInvoice
) -> str | None:
	"""RT-1688: the tax rows are exactly the ones sent (none while the VAT switch is off, D4)."""
	held = persisted.taxes if persisted.taxes or not persisted.tax_rows else None
	if expected is None:  # replay: no row, or the one included VAT row the Connector sends
		if not persisted.tax_rows:
			return None
		if held is not None and len(held) == 1 and held[0][0] == _VAT_CHARGE_TYPE and held[0][3]:
			return None
		return f"document carries {persisted.tax_rows} tax row(s) that are not a Retail Tower VAT row"
	if not expected:
		if persisted.tax_rows:
			return (
				f"document carries {persisted.tax_rows} tax row(s); Retail Tower sent none (tax deferred, D4)"
			)
		return None
	if held != expected:
		return f"document tax rows {held!r} are not the sent {expected!r}"
	return None


def _lines_mismatch(
	expected: Sequence[ExpectedLine],
	rows: Sequence[Mapping[str, object]],
	full: bool,
	taxes: tuple[tuple[str, str, str, bool], ...],
) -> str | None:
	if len(rows) != len(expected):
		return f"ERPNext holds {len(rows)} item row(s); Retail Tower sent {len(expected)} line(s)"
	for pos, (line, row) in enumerate(zip(expected, rows, strict=True), start=1):
		reason = _line_mismatch(line, row, full) or _line_rate_mismatch(line, row, taxes)
		if reason:
			return f"line {pos} {reason}"
	return None


def _line_mismatch(line: ExpectedLine, row: Mapping[str, object], full: bool) -> str | None:
	"""``full`` = RT-377+ invoice: also no ERP-derived list price, discount or margin."""
	sent = _sent_values_mismatch(line, row) or _item_tax_mismatch(line, row)
	if sent or not full:
		return sent
	return _adjustment_mismatch(line, row)


def _sent_values_mismatch(line: ExpectedLine, row: Mapping[str, object]) -> str | None:
	"""The first sent text or number ERPNext does not hold (lazy: stops at the first mismatch)."""
	text = (_text_mismatch(field, getattr(line, field), row) for field in _LINE_TEXT_FIELDS)
	numbers = (_number_mismatch(field, getattr(line, field), row) for field in _LINE_NUMBER_FIELDS)
	return next(filter(None, chain(text, numbers)), None)


def _item_tax_mismatch(line: ExpectedLine, row: Mapping[str, object]) -> str | None:
	"""ERPNext set or replaced the line's Item Tax Template on a VAT invoice (``None`` = exempt)."""
	held = _text(row.get("item_tax_template")) or ""
	if line.item_tax_template is None or held == line.item_tax_template:
		return None
	return f"item_tax_template {held!r} is not the sent {line.item_tax_template!r} (it can change the line's VAT)"


def _line_rate_mismatch(
	line: ExpectedLine, row: Mapping[str, object], taxes: tuple[tuple[str, str, str, bool], ...]
) -> str | None:
	"""RTV-134: the VAT rate ERPNext applies to the line is not the one its category (or original) has."""
	if line.item_tax_rate is None or len(taxes) != 1:
		return None  # no VAT row: nothing applies to the line
	_, account, row_rate, _ = taxes[0]
	want = effective_rate(line.item_tax_rate, account, row_rate)
	held = effective_rate(row.get("item_tax_rate"), account, row_rate)
	return None if held == want else f"VAT rate {held} is not the sent {want}"


def _text_mismatch(field: str, want: str | None, row: Mapping[str, object]) -> str | None:
	"""``want=None`` is an exempt field."""
	if want is None or _text(row.get(field)) == want:
		return None
	return f"{field} {row.get(field)!r} is not the sent {want!r}"


def _number_mismatch(field: str, want: str, row: Mapping[str, object]) -> str | None:
	if _number(row.get(field)) == _number(want):
		return None
	return f"{field} {row.get(field)!r} is not the sent {want}"


def _adjustment_mismatch(line: ExpectedLine, row: Mapping[str, object]) -> str | None:
	"""ERPNext derived no list price, discount or margin Retail Tower did not send (D6, decision 658).

	RT-857: the list price and per-unit discount must be exactly the ones the Connector sent.
	"""
	list_price = line.rate if line.price_list_rate is None else line.price_list_rate
	if _number(row.get("price_list_rate")) != _number(list_price):
		return f"price_list_rate {row.get('price_list_rate')!r} is not the sent list price {list_price}"
	if _number(row.get("discount_amount") or 0) != _number(line.discount_amount):
		return (
			f"discount_amount {row.get('discount_amount')!r} is not the sent discount {line.discount_amount} "
			"(ERP-derived adjustment)"
		)
	for field in _ZERO_FIELDS:
		if _number(row.get(field) or 0) != 0:
			return f"{field} {row.get(field)!r} is not zero (ERP-derived adjustment)"
	if row.get("margin_type"):
		return f"margin_type {row.get('margin_type')!r} is set (ERP-derived margin)"
	return None


def _text(value: object) -> str | None:
	"""A persisted text value as a string (``None`` stays ``None``)."""
	return None if value is None else str(value)


def _number(value: object) -> Decimal | None:
	"""Exact decimal of a persisted or sent number; ``None`` (or unparseable) never equals a number."""
	if value is None or isinstance(value, bool):
		return None
	try:
		return Decimal(str(value))
	except InvalidOperation:
		return None
