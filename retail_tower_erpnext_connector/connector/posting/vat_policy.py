# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1688 (W10 I-9a, part 2) — the VAT row a Retail Tower invoice carries (pure).

Owner decision 2026-12-03 (RT-1685): shelf prices are VAT-inclusive at 14%, and the per-tenant switch
is the ``disabled`` flag of the site's ``RT VAT 14% included`` Sales Taxes and Charges Template
(``provisioner/vat.py``). Plan: Confluence page 105807873, section 3.

* **Switch on** (a :class:`VatRow` is passed): the invoice carries exactly one tax row,
  ``On Net Total`` at the template's rate with ``included_in_print_rate = 1``. ERPNext's own tax engine
  backs the net revenue out of the inclusive rates, so the line rates and amounts, the grand total, the
  tenders and the representation check stay what Retail Tower sent. The feed's ``taxAmount`` is then
  informational: posting-feed (2b) says the Connector must not derive tax from it, and it is not
  adjusted for discounts, clawbacks or give-backs.
* **Switch off** (``None``): nothing changes. A non-zero ``taxAmount`` is still refused (RT-1312 F5),
  because no tax row would carry it.
* **Credit notes** copy the treatment of their ORIGINAL invoice (:func:`vat_from_invoice_rows`), so a
  return of a sale posted before the switch was turned on posts without tax, and one posted with VAT
  reverses its VAT, whatever the switch says today. While the switch is off, the credit note carries the
  row without naming the template, because ERPNext refuses a disabled one (RTV-110).
* **A line's own category** (RTV-134, ``SaleLine.vatTreatment``, with the switch on): a ``zero_rated`` or
  ``exempt`` line names the site's Item Tax Template for it, and ERPNext takes no VAT out of that line; ``other``
  and ``unclassified`` are refused. A line without the field posts at the standard rate, as before, unless the
  site is marked "line treatment required": then its page is held. A credit note copies the template of the
  original row instead of reading the category.

This module imports NO frappe.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from .contracts import PostingWorkItem, SaleLine

# The site's Sales Taxes and Charges Template (``provisioner/vat.py``): its ``disabled`` flag IS the switch.
SITE_TEMPLATE_TITLE = "RT VAT 14% included"
CHARGE_TYPE = "On Net Total"
DESCRIPTION = "VAT 14%"
# RTV-134: the site's Item Tax Templates (``provisioner/vat.py``) by the category they stand for, and the rate
# each puts on the VAT account ("N/A" is ERPNext's own mark for a tax that does not apply).
NOT_APPLICABLE = "N/A"
ITEM_TEMPLATE_TITLES = {"zero_rated": "RT VAT zero rated", "exempt": "RT VAT exempt"}
_ITEM_TEMPLATE_RATES = {"zero_rated": "0", "exempt": NOT_APPLICABLE}
_NOT_POSTABLE = frozenset({"other", "unclassified"})
_NAMES_SHOWN = 5


class UnsupportedTaxRows(Exception):
	"""The original invoice carries tax rows this Connector did not send (or several): its credit note
	cannot copy them exactly, so it is refused (``validation``) rather than posted with a guessed tax."""

	def __init__(self, detail: str) -> None:
		super().__init__(f"original invoice tax rows are not a Retail Tower VAT row: {detail}")


@dataclass(frozen=True)
class VatRow:
	"""The one included VAT row: its template (``None`` when copied from an invoice without one), the
	tax account and the rate as an exact-decimal string."""

	template: str | None
	account: str
	rate: str

	def tax_row(self) -> dict:
		return {
			"charge_type": CHARGE_TYPE,
			"account_head": self.account,
			"rate": self.rate,
			"included_in_print_rate": 1,
			"description": DESCRIPTION,
		}


class LineTreatmentNotPostable(Exception):
	"""RTV-134: VAT is on and lines have no category that can be posted. Refused (``validation``), naming them."""

	def __init__(self, lines: Sequence[SaleLine]) -> None:
		names = ", ".join(
			f"{line.line_name!r} ({'not decided' if line.vat_treatment == 'unclassified' else 'other rate'})"
			for line in lines[:_NAMES_SHOWN]
		)
		more = f" and {len(lines) - _NAMES_SHOWN} more" if len(lines) > _NAMES_SHOWN else ""
		super().__init__(
			f"VAT category not postable on {len(lines)} line(s): {names}{more}. "
			"Choose standard, zero-rated or exempt for the product, then repair the sale"
		)


class LineTemplateMissing(Exception):
	"""RTV-134: the site lacks a right Item Tax Template for a line's category, or requires a category that the line
	does not have. The page is normally held before
	this; a sale that gets here is offered again, never posted at another rate."""


class PageHeld(Exception):
	"""RTV-134: nothing of the page may be posted or answered yet; the cursor stays before it."""


def normalise_rate(value: object) -> str:
	"""``14.0`` / ``"14.000000000"`` -> ``"14"``; an unparseable value stays as given (never equal)."""
	try:
		return format(Decimal(str(value)).normalize(), "f")
	except InvalidOperation, ValueError:
		return str(value)


def apply_vat(doc: dict, vat: VatRow | None) -> dict:
	"""Add the included VAT row to a built Sales Invoice payload (in place); no-op when ``vat`` is None."""
	if vat is None:
		return doc
	if vat.template:
		doc["taxes_and_charges"] = vat.template
	doc["taxes"] = [vat.tax_row()]
	return doc


def informational_tax(work_item: PostingWorkItem) -> PostingWorkItem:
	"""The work item with every ``taxAmount`` dropped: with VAT on, ERPNext computes the tax and the feed
	amount is informational (posting-feed 2b), so it must not trip the switch-off refusal."""
	sale = work_item.sale
	lines = tuple(dataclasses.replace(line, tax_amount=None) for line in sale.lines)
	work_item = dataclasses.replace(work_item, sale=dataclasses.replace(sale, lines=lines))
	ref = work_item.reversal_of
	if ref is not None and ref.return_lines:
		returned = tuple(dataclasses.replace(line, tax_amount=None) for line in ref.return_lines)
		work_item = dataclasses.replace(
			work_item, reversal_of=dataclasses.replace(ref, return_lines=returned)
		)
	return work_item


def vat_from_template_rows(template: str, rows: Iterable[Mapping[str, object]]) -> VatRow | None:
	"""The :class:`VatRow` of an enabled ``RT VAT`` template; ``None`` when it does not hold exactly one
	included ``On Net Total`` row (the switch then reads as off and the health check reports it)."""
	rows = list(rows)
	if len(rows) != 1:
		return None
	row = rows[0]
	if row.get("charge_type") != CHARGE_TYPE or not int(row.get("included_in_print_rate") or 0):
		return None
	return VatRow(
		template=template, account=str(row.get("account_head")), rate=normalise_rate(row.get("rate"))
	)


def vat_from_invoice_rows(template: object, rows: Iterable[Mapping[str, object]]) -> VatRow | None:
	"""The treatment a credit note copies from its ORIGINAL invoice: ``None`` for no tax row, the
	:class:`VatRow` for exactly one included ``On Net Total`` row, :class:`UnsupportedTaxRows` otherwise."""
	rows = list(rows)
	if not rows:
		return None
	if len(rows) != 1:
		raise UnsupportedTaxRows(f"{len(rows)} rows")
	vat = vat_from_template_rows(str(template) if template else "", rows)
	if vat is None:
		raise UnsupportedTaxRows(f"{rows[0].get('charge_type')!r} row is not an included On Net Total row")
	return dataclasses.replace(vat, template=str(template) if template else None)


def expected_tax_rows(payload: Mapping[str, object]) -> tuple[tuple[str, str, str, bool], ...]:
	"""``(charge_type, account_head, rate, included)`` of each tax row in a payload or a document."""
	return tuple(
		(
			str(row.get("charge_type")),
			str(row.get("account_head")),
			normalise_rate(row.get("rate")),
			bool(int(row.get("included_in_print_rate") or 0)),
		)
		for row in payload.get("taxes") or ()
	)


# --- RTV-134: a line's own VAT category ------------------------------------------------------------


def item_template_matches(treatment: str, account: str, rows: Iterable[Mapping[str, object]]) -> bool:
	"""The Item Tax Template holds exactly the one row its category stands for, on the VAT account."""
	rows = list(rows)
	if len(rows) != 1 or rows[0].get("tax_type") != account:
		return False
	not_applicable = bool(int(rows[0].get("not_applicable") or 0))
	held = NOT_APPLICABLE if not_applicable else normalise_rate(rows[0].get("tax_rate") or 0)
	return held == _ITEM_TEMPLATE_RATES[treatment]


def line_tax_rates(treatment: str | None, account: str) -> str | None:
	"""The ``item_tax_rate`` ERPNext must hold for a line of this category: ``"{}"`` = the VAT row's own rate,
	``None`` = unknown (no category, or one that cannot be posted)."""
	if treatment == "standard":
		return "{}"
	rate = _ITEM_TEMPLATE_RATES.get(treatment or "")
	return None if rate is None else json.dumps({account: rate})


def effective_rate(item_tax_rate: object, account: str, row_rate: str) -> str:
	"""The rate ERPNext applies to a line for ``account``: the line's own (``item_tax_rate``, JSON), else the tax
	row's. This is ERPNext's rule (``taxes_and_totals._get_tax_rate``), read here, not a calculation."""
	try:
		rates = json.loads(str(item_tax_rate)) if item_tax_rate else {}
	except ValueError:
		return f"unreadable {item_tax_rate!r}"
	if not isinstance(rates, dict):
		return f"unreadable {item_tax_rate!r}"
	return normalise_rate(rates[account]) if account in rates else row_rate


def apply_line_treatments(
	items: list[dict], lines: Sequence[SaleLine], vat: VatRow, templates: Mapping[str, str]
) -> None:
	"""Put each line's VAT category on its item row (in place). A line without the field is left as it was."""
	refused = [line for line in lines if line.vat_treatment in _NOT_POSTABLE]
	if refused:
		raise LineTreatmentNotPostable(refused)
	for item, line in zip(items, lines, strict=True):
		treatment = line.vat_treatment
		if treatment is None:
			continue
		if treatment != "standard" and treatment not in templates:
			raise LineTemplateMissing(f"Item Tax Template {ITEM_TEMPLATE_TITLES[treatment]!r} is not right")
		# An empty text, not a missing field: ERPNext fills a missing one from the Item or its Item Group.
		item["item_tax_template"] = "" if treatment == "standard" else templates[treatment]
		item["item_tax_rate"] = line_tax_rates(treatment, vat.account)


def sale_lines(items: Iterable[PostingWorkItem]) -> list[tuple[PostingWorkItem, SaleLine]]:
	"""Every line of the new sales among ``items``. A reversal copies its original and needs no category."""
	return [(item, line) for item in items if item.kind == "sale_post" for line in item.sale.lines]


def hold_reason(
	items: Iterable[PostingWorkItem], *, required: bool, templates: Mapping[str, str]
) -> str | None:
	"""Why a page must wait while VAT is on, or ``None``. ``required`` is the site's own mark."""
	for item, line in sale_lines(items):
		treatment = line.vat_treatment
		if treatment is None and required:
			return f"sale {item.external_id} has a line without a VAT category, and this site requires one"
		if treatment in ITEM_TEMPLATE_TITLES and treatment not in templates:
			title = ITEM_TEMPLATE_TITLES[treatment]
			return f"Item Tax Template {title!r} is missing, disabled or changed; sale {item.external_id} needs it"
	return None
