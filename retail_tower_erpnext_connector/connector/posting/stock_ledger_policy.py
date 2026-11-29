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
) -> None:
	"""Raise :class:`StockLedgerMismatch` unless every stock row posted exactly its stock effect.

	``rows`` are the submitted invoice's item rows ``(name, idx, item_code, stock_qty, warehouse)``, ``ledger``
	its live Stock Ledger Entries ``(voucher_detail_no, actual_qty, warehouse)`` and ``stock_items`` the Item codes
	that maintain stock. A sale moves stock out (``inward`` False); a credit note moves it back in.

	``persisted``: the invoice was posted earlier (a replay or a lost-ack recovery), so ``stock_items`` is TODAY's
	Item flag, not the one ERPNext used at submit. An Item made a stock Item after the sale left that row with no
	SLE, legitimately, so a stock row with NO entry is tolerated there (it cannot be proven either way). A wrong,
	duplicated or stray entry is still a mismatch. Inside the submit savepoint (``persisted`` False) the flag is the
	one ERPNext just used, and a missing entry is a mismatch.
	"""
	stock_rows = 0
	for row in sorted(rows, key=lambda r: int(r.get("idx") or 0)):  # type: ignore[call-overload]
		pos = int(row.get("idx") or 0)  # type: ignore[call-overload]
		sles = [sle for sle in ledger if sle.get("voucher_detail_no") == row.get("name")]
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
