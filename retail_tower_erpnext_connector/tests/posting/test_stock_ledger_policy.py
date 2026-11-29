# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1285 (RT-293 Gate 8 (a), G8-3) — local unit tests for the pure Stock Ledger post-write check (no frappe).

Decisions 890-892: HTTP success is not proof. After submit, every stock row of a Sales Invoice, Return or void
credit note must have exactly one live Stock Ledger Entry, on the expected Warehouse, for exactly its stock quantity
with the right sign; a non-stock row has none; the SLE count equals the stock-row count. Batch rows are checked here
too (one SLE each); their bundle stays under the RT-452 check.
"""

import pytest

from retail_tower_erpnext_connector.connector.posting import stock_ledger_policy as slp

_WH = "Stores - RT"
_OTHER_WH = "Finished Goods - RT"


def _row(name, idx, item, qty, warehouse=_WH):
	return {"name": name, "idx": idx, "item_code": item, "stock_qty": qty, "warehouse": warehouse}


def _sle(row, qty, warehouse=_WH):
	return {"voucher_detail_no": row, "actual_qty": qty, "warehouse": warehouse}


_STOCK = {"TEA", "SUGAR", "RICE-BATCH"}


def _verify(rows, ledger, *, inward=False, frozen=None):
	slp.verify_stock_ledger(rows, ledger, stock_items=_STOCK, inward=inward, frozen_warehouse=frozen)


class TestSale:
	def test_match_passes(self):
		rows = [_row("r1", 1, "TEA", "2"), _row("r2", 2, "SUGAR", "1.5")]
		_verify(rows, [_sle("r1", "-2"), _sle("r2", "-1.500000000")])

	def test_missing_sle_is_a_mismatch(self):
		rows = [_row("r1", 1, "TEA", "2"), _row("r2", 2, "SUGAR", "1")]
		with pytest.raises(slp.StockLedgerMismatch, match="row 2: 0 Stock Ledger Entries"):
			_verify(rows, [_sle("r1", "-2")])

	def test_extra_sle_for_a_row_is_a_mismatch(self):
		rows = [_row("r1", 1, "TEA", "2")]
		with pytest.raises(slp.StockLedgerMismatch, match="row 1: 2 Stock Ledger Entries"):
			_verify(rows, [_sle("r1", "-1"), _sle("r1", "-1")])

	def test_sle_for_no_invoice_row_is_a_mismatch(self):
		rows = [_row("r1", 1, "TEA", "2")]
		with pytest.raises(slp.StockLedgerMismatch, match="2 live Stock Ledger Entries for 1 stock row"):
			_verify(rows, [_sle("r1", "-2"), _sle("ghost", "-1")])

	def test_wrong_warehouse_is_a_mismatch(self):
		rows = [_row("r1", 1, "TEA", "2")]
		with pytest.raises(slp.StockLedgerMismatch, match="row 1: the Stock Ledger Entry is on"):
			_verify(rows, [_sle("r1", "-2", warehouse=_OTHER_WH)])

	def test_frozen_warehouse_is_the_reference(self):
		# The row and its SLE agree, but neither is the warehouse the feed froze.
		rows = [_row("r1", 1, "TEA", "2", warehouse=_OTHER_WH)]
		with pytest.raises(slp.StockLedgerMismatch, match="row 1: the Stock Ledger Entry is on"):
			_verify(rows, [_sle("r1", "-2", warehouse=_OTHER_WH)], frozen=_WH)

	def test_wrong_quantity_is_a_mismatch(self):
		rows = [_row("r1", 1, "TEA", "2")]
		with pytest.raises(slp.StockLedgerMismatch, match="row 1: the Stock Ledger Entry moved -1"):
			_verify(rows, [_sle("r1", "-1")])

	def test_wrong_sign_is_a_mismatch(self):
		rows = [_row("r1", 1, "TEA", "2")]
		with pytest.raises(slp.StockLedgerMismatch, match="moved 2, expected -2"):
			_verify(rows, [_sle("r1", "2")])

	def test_non_stock_row_with_an_sle_is_a_mismatch(self):
		rows = [_row("r1", 1, "TEA", "2"), _row("r2", 2, "SERVICE", "1")]
		with pytest.raises(slp.StockLedgerMismatch, match="row 2: a non-stock row has 1 Stock Ledger Entr"):
			_verify(rows, [_sle("r1", "-2"), _sle("r2", "-1")])

	def test_non_stock_rows_without_sle_pass(self):
		rows = [_row("r1", 1, "TEA", "2"), _row("r2", 2, "SERVICE", "1")]
		_verify(rows, [_sle("r1", "-2")])

	def test_mixed_batch_and_non_batch_invoice(self):
		# A batch row has one SLE like any stock row; its bundle is the RT-452 check, not this one.
		rows = [_row("r1", 1, "TEA", "2"), _row("r2", 2, "RICE-BATCH", "3"), _row("r3", 3, "SERVICE", "1")]
		_verify(rows, [_sle("r1", "-2"), _sle("r2", "-3")])
		with pytest.raises(slp.StockLedgerMismatch, match="row 2: 0 Stock Ledger Entries"):
			_verify(rows, [_sle("r1", "-2")])


class TestCreditNote:
	def test_return_moves_stock_back_in(self):
		# A credit note row carries a negative qty; its stock_qty may come back signed either way.
		rows = [_row("r1", 1, "TEA", "-2")]
		_verify(rows, [_sle("r1", "2")], inward=True)

	def test_return_with_outward_sle_is_a_mismatch(self):
		rows = [_row("r1", 1, "TEA", "-2")]
		with pytest.raises(slp.StockLedgerMismatch, match="moved -2, expected 2"):
			_verify(rows, [_sle("r1", "-2")], inward=True)


def test_inputs_are_not_mutated():
	rows = [_row("r1", 1, "TEA", "2")]
	ledger = [_sle("r1", "-2")]
	before = ([dict(r) for r in rows], [dict(s) for s in ledger])
	_verify(rows, ledger)
	assert (rows, ledger) == before


class TestPersistedDocument:
	"""RT-1285 review: a persisted invoice is judged by TODAY's Item flag, which may have changed since posting."""

	def test_a_stock_row_with_no_sle_is_tolerated_on_a_persisted_document(self):
		# The Item was a service when the sale posted (no SLE) and has since been made a stock Item.
		rows = [_row("r1", 1, "TEA", "2"), _row("r2", 2, "SUGAR", "1")]
		slp.verify_stock_ledger(rows, [_sle("r1", "-2")], stock_items=_STOCK, inward=False, persisted=True)

	def test_a_wrong_sle_is_still_a_mismatch_on_a_persisted_document(self):
		rows = [_row("r1", 1, "TEA", "2")]
		with pytest.raises(slp.StockLedgerMismatch, match="moved -1, expected -2"):
			slp.verify_stock_ledger(
				rows, [_sle("r1", "-1")], stock_items=_STOCK, inward=False, persisted=True
			)

	def test_an_extra_sle_is_still_a_mismatch_on_a_persisted_document(self):
		rows = [_row("r1", 1, "TEA", "2")]
		with pytest.raises(slp.StockLedgerMismatch, match="an entry matches no invoice row"):
			slp.verify_stock_ledger(
				rows,
				[_sle("r1", "-2"), _sle("ghost", "-1")],
				stock_items=_STOCK,
				inward=False,
				persisted=True,
			)

	def test_a_missing_sle_is_still_a_mismatch_inside_the_savepoint(self):
		rows = [_row("r1", 1, "TEA", "2"), _row("r2", 2, "SUGAR", "1")]
		with pytest.raises(slp.StockLedgerMismatch, match="row 2: 0 Stock Ledger Entries"):
			slp.verify_stock_ledger(rows, [_sle("r1", "-2")], stock_items=_STOCK, inward=False)
