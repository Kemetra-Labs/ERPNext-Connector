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

This module imports NO frappe.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from .contracts import PostingWorkItem

# The site's Sales Taxes and Charges Template (``provisioner/vat.py``): its ``disabled`` flag IS the switch.
SITE_TEMPLATE_TITLE = "RT VAT 14% included"
CHARGE_TYPE = "On Net Total"
DESCRIPTION = "VAT 14%"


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
