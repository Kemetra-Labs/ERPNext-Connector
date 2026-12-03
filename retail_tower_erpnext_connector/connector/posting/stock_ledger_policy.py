# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""Pure Stock Ledger post-write check for stock-moving Sales Invoices (RT-1285, RT-293 Gate 8 (a), G8-3 / G8-4).

Decisions 890-892: HTTP success is not proof. Before RT-1285 only **batch** rows were checked after submit
(RT-452 :func:`batch_policy.verify_batch_postings`); a plain stock row could post a wrong stock effect and still be
acked ``posted``. :func:`verify_stock_ledger` closes that for every row of a sale, a Return and a void credit note:

  * every row whose Item is a stock item has exactly one live Stock Ledger Entry (``voucher_detail_no`` = the row);
  * that SLE is on the expected Warehouse: the feed's frozen ``warehouseRef`` when the work item carries one, else
    the row's own Warehouse (a credit note restores to its original row's Warehouse);
  * its ``actual_qty`` is exactly -``stock_qty`` for a sale and +``stock_qty`` for a credit note;
  * a non-stock row has no SLE, and the live SLE count equals the stock-row count (no stray entry).

Batch rows are stock rows here too (one SLE each); their bundle stays under the RT-452 check, which this extends and
does not replace. Serial Items never reach submit (RT-50 Q11). Bin, valuation and GL are out of scope (Q6: SLE only).

RT-1632: a Product Bundle row (an invoice row with Packed Item rows) has no SLE of its own. ERPNext v16 writes one
SLE per packed stock component, and its ``voucher_detail_no`` names the bundle's Sales Invoice Item row, not the
Packed Item (``selling_controller.get_item_list``; bench evidence on RT-1632). So for such a row:

  * each packed component whose Item is a stock item has exactly one live SLE (same row, same ``item_code``);
  * on the expected Warehouse (the frozen one, else the bundle row's own Warehouse);
  * for exactly -``qty`` of the Packed Item for a sale and +``qty`` for a credit note (the packed ``qty`` is already
    the component quantity times the row's stock quantity);
  * a non-stock component has no SLE, and the row has no entry for anything that is not one of its components.

Quantities are compared as :class:`Decimal` from their string form, never as floats. A mismatch is never reported
as success; the glue maps it (inside the submit savepoint: rollback → ``validation``; on a persisted document:
``reconciliation_required``, the document stays, 893). This module imports NO frappe and never mutates its inputs.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from decimal import Decimal


class StockLedgerMismatch(Exception):
	"""ERPNext's Stock Ledger for the invoice is not the intended stock effect (RT-1285, ``validation``)."""


def verify_stock_ledger(
	rows: Sequence[Mapping[str, object]],
	ledger: Sequence[Mapping[str, object]],
	*,
	stock_items: Collection[str],
	inward: bool,
	frozen_warehouse: str | None = None,
	persisted: bool = False,
	packed: Sequence[Mapping[str, object]] = (),
) -> None:
	"""Raise :class:`StockLedgerMismatch` unless every stock row posted exactly its stock effect.

	``rows`` are the submitted invoice's item rows ``(name, idx, item_code, stock_qty, warehouse)``, ``ledger``
	its live Stock Ledger Entries ``(voucher_detail_no, item_code, actual_qty, warehouse)`` and ``stock_items`` the
	Item codes that maintain stock (the packed components' too). A sale moves stock out (``inward`` False); a credit
	note moves it back in. ``packed`` are the invoice's Packed Item rows ``(idx, parent_detail_docname, item_code,
	qty)``: a row that has any is a Product Bundle row and is held to its components (RT-1632).

	``persisted``: the invoice was posted earlier (a replay or a lost-ack recovery), so ``stock_items`` is TODAY's
	Item flag, not the one ERPNext used at submit. An Item made a stock Item after the sale left that row with no
	SLE, legitimately, so a stock row with NO entry is tolerated there (it cannot be proven either way). A wrong,
	duplicated or stray entry is still a mismatch. Inside the submit savepoint (``persisted`` False) the flag is the
	one ERPNext just used, and a missing entry is a mismatch. The same holds for a bundle's packed components.
	"""
	stock_rows = 0
	for row in sorted(rows, key=lambda r: int(r.get("idx") or 0)):  # type: ignore[call-overload]
		pos = int(row.get("idx") or 0)  # type: ignore[call-overload]
		sles = [sle for sle in ledger if sle.get("voucher_detail_no") == row.get("name")]
		components = [p for p in packed if p.get("parent_detail_docname") == row.get("name")]
		if components:
			stock_rows += _check_bundle_row(
				pos,
				row,
				components,
				sles,
				stock_items=stock_items,
				inward=inward,
				frozen_warehouse=frozen_warehouse,
				persisted=persisted,
			)
			continue
		if row.get("item_code") not in stock_items:
			if sles:
				raise StockLedgerMismatch(f"row {pos}: a non-stock row has {len(sles)} Stock Ledger Entries")
			continue
		if persisted and not sles:
			continue
		stock_rows += 1
		_check_row(pos, row, sles, inward=inward, frozen_warehouse=frozen_warehouse)
	if len(ledger) != stock_rows:
		raise StockLedgerMismatch(
			f"{len(ledger)} live Stock Ledger Entries for {stock_rows} stock row(s): an entry matches no invoice row"
		)


def _check_bundle_row(
	pos: int,
	row: Mapping[str, object],
	components: Sequence[Mapping[str, object]],
	sles: Sequence[Mapping[str, object]],
	*,
	stock_items: Collection[str],
	inward: bool,
	frozen_warehouse: str | None,
	persisted: bool,
) -> int:
	"""RT-1632: one SLE per packed stock component of the bundle row, nothing else. Returns the entries matched."""
	unmatched = list(sles)
	matched = 0
	for component in sorted(components, key=lambda p: int(p.get("idx") or 0)):  # type: ignore[call-overload]
		code = component.get("item_code")
		qty = abs(Decimal(str(component.get("qty") or 0)))
		if code not in stock_items or not qty:
			continue  # ERPNext writes no entry for a non-stock or zero-quantity component
		candidates = [sle for sle in unmatched if sle.get("item_code") == code]
		if not candidates:
			if persisted:
				continue  # today's Item flag may not be the one used at submit, see verify_stock_ledger
			raise StockLedgerMismatch(
				f"row {pos}: no Stock Ledger Entry for the bundle's packed component {code!r}"
			)
		expected = qty if inward else -qty
		warehouse = frozen_warehouse or row.get("warehouse")
		exact = [
			sle
			for sle in candidates
			if sle.get("warehouse") == warehouse and Decimal(str(sle.get("actual_qty"))) == expected
		]
		if not exact:
			sle = candidates[0]
			if sle.get("warehouse") != warehouse:
				raise StockLedgerMismatch(
					f"row {pos}: the Stock Ledger Entry for the bundle's packed component {code!r} is on"
					f" {sle.get('warehouse')!r}, expected {warehouse!r}"
				)
			raise StockLedgerMismatch(
				f"row {pos}: the Stock Ledger Entry for the bundle's packed component {code!r} moved"
				f" {Decimal(str(sle.get('actual_qty'))).normalize()}, expected {expected.normalize()}"
			)
		unmatched.remove(exact[0])
		matched += 1
	if unmatched:
		codes = sorted(str(sle.get("item_code")) for sle in unmatched)
		raise StockLedgerMismatch(
			f"row {pos}: {len(unmatched)} Stock Ledger Entr{'y' if len(unmatched) == 1 else 'ies'} for {codes}"
			" match no packed stock component of the bundle"
		)
	return matched


def _check_row(
	pos: int,
	row: Mapping[str, object],
	sles: Sequence[Mapping[str, object]],
	*,
	inward: bool,
	frozen_warehouse: str | None,
) -> None:
	"""Exactly one SLE for the row, on the expected Warehouse, for exactly its signed stock quantity."""
	if len(sles) != 1:
		raise StockLedgerMismatch(f"row {pos}: {len(sles)} Stock Ledger Entries, expected exactly 1")
	sle = sles[0]
	warehouse = frozen_warehouse or row.get("warehouse")
	if sle.get("warehouse") != warehouse:
		raise StockLedgerMismatch(
			f"row {pos}: the Stock Ledger Entry is on {sle.get('warehouse')!r}, expected {warehouse!r}"
		)
	stock_qty = abs(Decimal(str(row.get("stock_qty") or 0)))
	expected = stock_qty if inward else -stock_qty
	actual = Decimal(str(sle.get("actual_qty")))
	if actual != expected:
		raise StockLedgerMismatch(
			f"row {pos}: the Stock Ledger Entry moved {actual.normalize()}, expected {expected.normalize()}"
		)
