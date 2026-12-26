# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""Void or return of a credit sale (RTV-112): one credit note that lowers what the payer owes.

The credit note is built by the ordinary reversal builders on the payer's Customer: the cash paid out
(possibly none) is its payments, and Backend-Core's ``receivableAdjustment`` is the rest.

ERPNext then needs one decision, ``update_outstanding_for_self``:

* the original invoice still owes at least the adjustment: ``0``, so the debt on that invoice goes down;
* otherwise (the payer already paid some or all of it): ``1``, so the credit note keeps the adjustment as
  the payer's open credit and the original never goes below zero.

ERPNext itself does this for a credit note with no payments, but not for one with payments (``is_pos``).
There it also leaves the credit note with a false open amount that it would offer to pay out again; the
glue clears it with ERPNext's own ``update_voucher_outstanding``.

This module imports NO frappe.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal

from .contracts import PostingWorkItem
from .tender import SETTLED_FIELDS, SettlementDrift, _assert_party_currency, _assert_requested_total


def is_credit_reversal(work_item: PostingWorkItem) -> bool:
	"""A reversal of a sale that carries payer responsibilities."""
	return work_item.kind == "reversal" and bool(work_item.sale.responsibilities)


def payer_of(work_item: PostingWorkItem) -> str | None:
	"""The payer's ERPNext Customer link (the parse allows exactly one responsibility)."""
	(responsibility,) = work_item.sale.responsibilities
	return responsibility.payer_external_ref


def adjustment_of(work_item: PostingWorkItem) -> Decimal:
	"""The debt this reversal cancels; 0 when everything reversed was paid out in cash."""
	ref = work_item.reversal_of
	adjustment = ref.receivable_adjustment if ref is not None else None
	return Decimal(adjustment.amount) if adjustment is not None else Decimal(0)


def adjustment_amounts(work_item: PostingWorkItem) -> list[str]:
	"""The adjustment as ``build_payments`` responsibility amounts (``"0"`` keeps the coverage check on)."""
	return [str(adjustment_of(work_item))]


def with_adjustment_remark(doc: dict, work_item: PostingWorkItem) -> None:
	ref = work_item.reversal_of
	adjustment = ref.receivable_adjustment if ref is not None else None
	if adjustment is not None:
		doc["remarks"] = (
			f"Retail Tower receivable adjustment {adjustment.adjustment_ref}: {adjustment.amount}"
		)


def outstanding_for_self(original_outstanding: object, adjustment: Decimal) -> int:
	"""``update_outstanding_for_self`` for a credit note that cancels ``adjustment`` of debt."""
	return 0 if Decimal(str(original_outstanding or 0)) >= adjustment else 1


def assert_credit_note_amounts(totals: Mapping[str, object], *, paid: str, total: str) -> None:
	"""Between insert and submit: ERPNext computed exactly the cash and the total that were sent."""
	_assert_party_currency(totals)
	values = {f: Decimal(str(totals.get(f) or 0)) for f in SETTLED_FIELDS}
	_assert_requested_total(values["grand_total"], total)
	residual = {f: values[f] for f in ("change_amount", "write_off_amount") if values[f]}
	if values["paid_amount"] != Decimal(paid) or residual:
		raise SettlementDrift(
			f"credit note does not settle as requested: paid_amount {values['paid_amount']} (requested {paid}), "
			f"residual {residual or 'none'} — rolled back, rejected as validation (RTV-112)"
		)


def assert_debt_lowered(
	*,
	for_self: int,
	adjustment: Decimal,
	original_before: object,
	original_after: object,
	credit_note_outstanding: object,
) -> None:
	"""After submit: the adjustment is on exactly one document, and nowhere twice."""
	before = Decimal(str(original_before or 0))
	after = Decimal(str(original_after or 0))
	held = Decimal(str(credit_note_outstanding or 0))
	want_after = before if for_self else before - adjustment
	want_held = -adjustment if for_self else Decimal(0)
	if after != want_after or held != want_held:
		raise SettlementDrift(
			f"the payer's debt did not move as requested: original outstanding {before} -> {after} "
			f"(expected {want_after}), credit note outstanding {held} (expected {want_held}) — "
			"rolled back, rejected as validation (RTV-112)"
		)
