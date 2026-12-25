# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1287, RT-1398 — the pure stock import read rule (``stock-import.yaml`` 1.1.0-draft), frappe-free.

A fake :class:`LedgerSource` stands in for ERPNext: it orders and filters ledger rows as the
frappe glue's SQL does (keyset on (``creation``, ``name``), ``creation`` ≤ cutoff). Covered: the
acceptance-criteria voucher families (Purchase Receipt and its return, Stock Entry Manufacture and
Repack, opening Stock Reconciliation, a cancelled voucher), batch rows, the provenance flag,
facts-only reporting of every voucher type, paging inside a ledger row, the settle cutoff, the
overlap re-read (same request → identical report), the refusal, and the time rendering.
"""

import re
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from retail_tower_erpnext_connector.connector.stock_import import reader as r
from retail_tower_erpnext_connector.connector.stock_import.contracts import LedgerKey, StockImportRequest

_WH = "Stores - RT"
_NOW = datetime(2026, 11, 11, 12, 0, 0)
_ZONE = ZoneInfo("Africa/Cairo")
_QTY_RE = re.compile(r"^-?[0-9]{1,15}(\.[0-9]{1,6})?$", re.ASCII)
_TIME_RE = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](\.[0-9]{1,6})?$", re.ASCII)
_ROW_KEYS = {
	"ledgerEntryRef",
	"entryIndex",
	"voucherType",
	"voucherNo",
	"voucherDetailNo",
	"purpose",
	"isReturn",
	"returnAgainst",
	"postingDate",
	"postingTime",
	"creation",
	"isCancelled",
	"actualQty",
	"stockUom",
	"erpnextItemRef",
	"erpnextBatchRef",
	"hasRetailProvenance",
	"correctionRef",
}


class FakeSource:
	def __init__(
		self,
		entries=(),
		bundles=None,
		facts=None,
		warehouses=(_WH,),
		now=_NOW,
		zone=_ZONE,
		items=None,
		groups=(),
		expiries=None,
	):
		self.entries = list(entries)
		self.bundles = bundles or {}
		self.facts = facts or {}
		self.warehouses = set(warehouses)
		self.now = now
		self.zone = zone
		self.items = items or {}
		self.reads = []
		self.item_reads = []
		self.groups = list(groups)
		self.expiries = expiries or {}
		self.expiry_reads = []
		self.delinked_reads = []
		self.unmatched = []

	def warehouse_exists(self, warehouse):
		return warehouse in self.warehouses

	def site_now(self):
		return self.now

	def site_timezone(self):
		return self.zone

	def read_ledger(self, warehouse, *, start, cutoff, limit):
		self.reads.append((start, cutoff, limit))
		rows = sorted(
			(e for e in self.entries if e[0] == warehouse), key=lambda e: (e[1].creation, e[1].name)
		)
		out = []
		for _, e in rows:
			if e.creation > cutoff:
				continue
			if start is not None:
				if start.name is None:
					if e.creation < start.creation:
						continue
				else:
					pos, s = (e.creation, e.name), (start.creation, start.name)
					if pos < s or (pos == s and not start.inclusive):
						continue
			out.append(e)
		return out[:limit]

	def bundle_entries(self, bundles):
		return {b: self.bundles[b] for b in bundles if b in self.bundles}

	def voucher_facts(self, vouchers):
		return {v: self.facts[v] for v in vouchers if v in self.facts}

	def delinked_groups(self, entries):
		names = {e.name for e in entries}
		self.delinked_reads.append(sorted(names))
		return [g for g in self.groups if names & {name for name, _ in g.rows}]

	def note_unmatched(self, entries):
		self.unmatched.extend(e.name for e in entries)

	def batch_expiries(self, batches):
		self.expiry_reads.append(batches)
		return {name: self.expiries[name] for name in batches if name in self.expiries}

	def reconciliation_items(self, details):
		self.item_reads.append(list(details))
		return {d: self.items[d] for d in details if d in self.items}


def sle(name, creation, *, vt="Purchase Receipt", vno="PR-1", detail="d1", qty=10.0, item="ITEM-1", **kw):
	return (
		kw.pop("warehouse", _WH),
		r.RawLedgerEntry(
			name=name,
			creation=creation,
			voucher_type=vt,
			voucher_no=vno,
			voucher_detail_no=detail,
			posting_date=kw.pop("posting_date", date(2026, 11, 11)),
			posting_time=kw.pop("posting_time", timedelta(hours=9, minutes=5, seconds=7)),
			is_cancelled=kw.pop("is_cancelled", False),
			actual_qty=qty,
			stock_uom=kw.pop("uom", "Nos"),
			item_code=item,
			batch_no=kw.pop("batch_no", None),
			serial_and_batch_bundle=kw.pop("bundle", None),
			is_tracked=kw.pop("is_tracked", False),
		),
	)


def request(after=None, max_rows=100, settle=300, warehouse=_WH):
	return StockImportRequest(
		request_ref="11111111-1111-4111-8111-111111111111",
		run_ref="22222222-2222-4222-8222-222222222222",
		page_seq=0,
		store_id="33333333-3333-4333-8333-333333333333",
		erpnext_warehouse_ref=warehouse,
		after=after,
		settle_seconds=settle,
		overlap_seconds=0,
		max_rows=max_rows,
		item_cursor="c-1",
	)


def at(minute, second=0, micro=0):
	return datetime(2026, 11, 11, 10, minute, second, micro)


def report(source, req=None):
	return r.read_report(source, req or request(), read_at="2026-11-11T10:00:00.000Z")


def wire_rows(rep):
	return [row.to_wire() for row in rep.rows]


# --- voucher families (facts only) ----------------------------------------------------------------


def test_purchase_receipt_with_new_batch_is_reported_with_its_batch():
	src = FakeSource(
		[sle("SLE-1", at(1), qty=12, bundle="SBB-1")],
		bundles={"SBB-1": [r.RawBundleEntry("BATCH-NEW", 12.0)]},
		facts={("Purchase Receipt", "PR-1"): r.VoucherFacts()},
	)
	[row] = wire_rows(report(src))
	assert row["voucherType"] == "Purchase Receipt"
	assert row["erpnextBatchRef"] == {"doctype": "Batch", "name": "BATCH-NEW"}
	assert row["actualQty"] == "12.000000"
	assert row["entryIndex"] == 0
	assert row["isReturn"] is False and row["returnAgainst"] is None
	assert row["hasRetailProvenance"] is False


def test_purchase_return_is_reported_negative_with_its_return_link():
	src = FakeSource(
		[sle("SLE-1", at(1), vno="PR-RET-1", qty=-3, bundle="SBB-R")],
		bundles={"SBB-R": [r.RawBundleEntry("BATCH-A", -3.0)]},
		facts={("Purchase Receipt", "PR-RET-1"): r.VoucherFacts(is_return=True, return_against="PR-1")},
	)
	[row] = wire_rows(report(src))
	assert row["isReturn"] is True
	assert row["returnAgainst"] == "PR-1"
	assert row["actualQty"] == "-3.000000"


@pytest.mark.parametrize("purpose", ["Manufacture", "Repack"])
def test_stock_entry_purpose_is_reported(purpose):
	src = FakeSource(
		[sle("SLE-1", at(1), vt="Stock Entry", vno="STE-1", qty=5)],
		facts={("Stock Entry", "STE-1"): r.VoucherFacts(purpose=purpose)},
	)
	[row] = wire_rows(report(src))
	assert (row["voucherType"], row["purpose"]) == ("Stock Entry", purpose)


def test_opening_stock_reconciliation_reports_the_ledger_actual_qty():
	src = FakeSource(
		[sle("SLE-1", at(1), vt="Stock Reconciliation", vno="MAT-RECO-1", qty=7.5)],
		facts={("Stock Reconciliation", "MAT-RECO-1"): r.VoucherFacts(purpose="Opening Stock")},
	)
	[row] = wire_rows(report(src))
	assert row["purpose"] == "Opening Stock"
	assert row["actualQty"] == "7.500000"  # the SLE's actual_qty as read (the delta: BENCH item)


def test_cancelled_voucher_reports_original_and_reverse_rows_in_read_order():
	src = FakeSource(
		[
			sle("SLE-REV", at(5), qty=-10, is_cancelled=True),
			sle("SLE-ORIG", at(1), qty=10, is_cancelled=True),
		],
	)
	rows = wire_rows(report(src))
	assert [(x["ledgerEntryRef"], x["isCancelled"], x["actualQty"]) for x in rows] == [
		("SLE-ORIG", True, "10.000000"),
		("SLE-REV", True, "-10.000000"),
	]
	assert rows[0]["voucherDetailNo"] == rows[1]["voucherDetailNo"] == "d1"


def test_every_voucher_type_is_reported_and_provenance_is_a_flag_only():
	src = FakeSource(
		[
			sle("SLE-1", at(1), vt="Sales Invoice", vno="SINV-1", qty=-1),
			sle("SLE-2", at(2), vt="Stock Entry", vno="STE-9", qty=-2),
		],
		facts={
			("Sales Invoice", "SINV-1"): r.VoucherFacts(is_return=False, has_retail_provenance=True),
			("Stock Entry", "STE-9"): r.VoucherFacts(purpose="Material Issue"),
		},
	)
	rows = wire_rows(report(src))
	assert [(x["voucherType"], x["hasRetailProvenance"]) for x in rows] == [
		("Sales Invoice", True),
		("Stock Entry", False),
	]


def test_correction_reference_is_reported_as_read():
	src = FakeSource(
		[sle("SLE-1", at(1), vt="Stock Reconciliation", vno="RECO-2", qty=1)],
		facts={
			("Stock Reconciliation", "RECO-2"): r.VoucherFacts(
				purpose="Stock Reconciliation", correction_ref="BG-7"
			)
		},
	)
	[row] = wire_rows(report(src))
	assert row["correctionRef"] == "BG-7"


def test_unknown_voucher_facts_report_the_does_not_apply_values():
	[row] = wire_rows(report(FakeSource([sle("SLE-1", at(1), vt="Delivery Note", vno="DN-1", detail="")])))
	assert row["purpose"] is None and row["isReturn"] is False and row["correctionRef"] is None
	assert row["voucherDetailNo"] is None  # ERPNext left it empty: reported as null


# --- batches --------------------------------------------------------------------------------------


def test_bundle_with_several_batches_gives_one_row_per_entry_with_the_ledger_sign():
	src = FakeSource(
		[sle("SLE-1", at(1), vt="Sales Invoice", vno="SINV-1", qty=-5, bundle="SBB-1")],
		bundles={"SBB-1": [r.RawBundleEntry("B1", -2.0), r.RawBundleEntry("B2", 3.0)]},
	)
	rows = wire_rows(report(src))
	assert [(x["entryIndex"], x["erpnextBatchRef"]["name"], x["actualQty"]) for x in rows] == [
		(0, "B1", "-2.000000"),
		(1, "B2", "-3.000000"),
	]
	assert {x["ledgerEntryRef"] for x in rows} == {"SLE-1"}


def test_legacy_batch_no_without_bundle_is_used():
	[row] = wire_rows(report(FakeSource([sle("SLE-1", at(1), batch_no="OLD-B")])))
	assert row["erpnextBatchRef"] == {"doctype": "Batch", "name": "OLD-B"}


def _batch_source(**kw):
	return FakeSource(
		[
			sle("SLE-1", at(1), batch_no="DATED"),
			sle("SLE-2", at(2), batch_no="UNDATED"),
			sle("SLE-3", at(3), batch_no="GONE"),
			sle("SLE-4", at(4)),
		],
		expiries={"DATED": "2026-01-31", "UNDATED": None},
		**kw,
	)


def test_each_batch_row_carries_the_batch_date_when_the_request_takes_it():
	# RTV-131: the date, null for none, and no key when the Batch cannot be read or there is no Batch.
	rows = wire_rows(report(_batch_source(), replace(request(), accepts_batch_expiry=True)))
	assert [row.get("batchExpiryDate", "absent") for row in rows] == ["2026-01-31", None, "absent", "absent"]


def test_no_batch_date_for_a_backend_that_does_not_take_it():
	src = _batch_source()
	assert all("batchExpiryDate" not in row for row in wire_rows(report(src)))
	assert src.expiry_reads == []


def test_accepts_batch_expiry_round_trips_the_pulled_request():
	wire = replace(request(), accepts_batch_expiry=True).to_wire()
	assert StockImportRequest.from_wire(wire).accepts_batch_expiry is True
	assert StockImportRequest.from_wire(request().to_wire()).accepts_batch_expiry is False


def test_serial_only_bundle_gives_one_row_with_no_batch():
	src = FakeSource(
		[sle("SLE-1", at(1), qty=2, bundle="SBB-S")],
		bundles={"SBB-S": [r.RawBundleEntry(None, 1.0), r.RawBundleEntry(None, 1.0)]},
	)
	[row] = wire_rows(report(src))
	assert (row["erpnextBatchRef"], row["entryIndex"], row["actualQty"]) == (None, 0, "2.000000")


# --- paging, settle and overlap -------------------------------------------------------------------


def _many():
	return FakeSource(
		[
			sle("SLE-A", at(1), qty=1),
			sle("SLE-B", at(2), qty=6, bundle="SBB-B"),
			sle("SLE-C", at(3), qty=1),
		],
		bundles={"SBB-B": [r.RawBundleEntry(f"B{i}", 2.0) for i in range(3)]},
	)


def _positions(rep):
	return [(x.ledger_entry_ref, x.entry_index) for x in rep.rows]


def test_pages_may_end_inside_a_ledger_row_and_continue_after_read_through():
	src = _many()
	first = report(src, request(max_rows=2))
	assert _positions(first) == [("SLE-A", 0), ("SLE-B", 0)]
	assert first.exhausted is False
	assert first.read_through == LedgerKey(r.render_creation(at(2), _ZONE), "SLE-B", 0)
	second = report(src, request(after=first.read_through, max_rows=2))
	assert _positions(second) == [("SLE-B", 1), ("SLE-B", 2)]
	assert second.exhausted is False
	third = report(src, request(after=second.read_through, max_rows=2))
	assert _positions(third) == [("SLE-C", 0)]
	assert third.exhausted is True


def test_exactly_max_rows_with_nothing_after_is_exhausted():
	rep = report(FakeSource([sle("SLE-A", at(1)), sle("SLE-B", at(2))]), request(max_rows=2))
	assert len(rep.rows) == 2 and rep.exhausted is True


def test_empty_page_is_exhausted_with_null_read_through():
	rep = report(FakeSource([]))
	assert rep.rows == () and rep.read_through is None and rep.exhausted is True
	assert rep.to_wire()["refusal"] is None


def test_rows_newer_than_the_settle_cutoff_are_not_read():
	src = FakeSource(
		[sle("SLE-OLD", _NOW - timedelta(seconds=301)), sle("SLE-NEW", _NOW - timedelta(seconds=299))]
	)
	rep = report(src, request(settle=300))
	assert _positions(rep) == [("SLE-OLD", 0)]
	assert src.reads[0][1] == _NOW - timedelta(seconds=300)


def test_overlap_reread_with_null_ledger_ref_starts_at_creation_inclusive():
	src = _many()
	after = LedgerKey(r.render_creation(at(2), _ZONE), None, None)
	assert _positions(report(src, request(after=after))) == [
		("SLE-B", 0),
		("SLE-B", 1),
		("SLE-B", 2),
		("SLE-C", 0),
	]


def test_overlap_reread_is_idempotent_same_request_same_body():
	src = _many()
	req = request(after=LedgerKey(r.render_creation(at(1), _ZONE), None, None))
	assert report(src, req).to_wire() == report(src, req).to_wire()


def test_after_in_another_offset_is_converted_to_site_time():
	src = _many()
	utc = datetime(2026, 11, 11, 8, 2, tzinfo=ZoneInfo("UTC")).isoformat()  # = 10:02 Cairo (UTC+2)
	rep = report(src, request(after=LedgerKey(utc, "SLE-B", 1)))
	assert _positions(rep) == [("SLE-B", 2), ("SLE-C", 0)]


def test_long_ledger_is_read_in_chunks_without_skipping():
	entries = [sle(f"SLE-{i:03d}", at(1, i % 60, i), qty=1) for i in range(30)]
	src = FakeSource(entries)
	rep = report(src, request(max_rows=25))
	assert [x.ledger_entry_ref for x in rep.rows] == sorted(e[1].name for e in entries)[:25]
	assert rep.exhausted is False


def test_other_warehouses_are_not_read():
	src = FakeSource([sle("SLE-X", at(1), warehouse="Other - RT"), sle("SLE-1", at(2))])
	assert _positions(report(src)) == [("SLE-1", 0)]


# --- refusal --------------------------------------------------------------------------------------


def test_unknown_warehouse_is_refused_and_nothing_is_read():
	src = FakeSource([sle("SLE-1", at(1))], warehouses=())
	rep = report(src)
	assert rep.to_wire() == {
		"rows": [],
		"readThrough": None,
		"exhausted": False,
		"readAt": "2026-11-11T10:00:00.000Z",
		"refusal": {"reason": "unknown_warehouse"},
	}
	assert src.reads == []


# --- wire shape and rendering ---------------------------------------------------------------------


def test_row_wire_has_every_field_and_valid_formats():
	src = FakeSource(
		[
			sle(
				"SLE-1",
				at(1, 2, 345),
				qty=1.23456789,
				posting_time=timedelta(hours=23, seconds=59, microseconds=5),
			)
		]
	)
	[row] = wire_rows(report(src))
	assert set(row) == _ROW_KEYS
	assert _QTY_RE.match(row["actualQty"]) and row["actualQty"] == "1.234568"
	assert _TIME_RE.match(row["postingTime"]) and row["postingTime"] == "23:00:59.000005"
	assert row["postingDate"] == "2026-11-11"
	assert row["creation"] == "2026-11-11T10:01:02.000345+02:00"
	assert row["erpnextItemRef"] == {"doctype": "Item", "name": "ITEM-1"}


def test_creation_in_a_repeated_dst_hour_uses_the_earlier_offset():
	zone = ZoneInfo("Africa/Cairo")  # 2026-10-30 00:00 local falls back to 2026-10-29 23:00
	text = r.render_creation(datetime(2026, 10, 29, 23, 30), zone)
	assert text == "2026-10-29T23:30:00.000000+03:00"
	assert r.to_site_time(text, zone) == datetime(2026, 10, 29, 23, 30)


def test_to_site_time_refuses_a_naive_value():
	with pytest.raises(ValueError):
		r.to_site_time("2026-11-11T10:00:00", _ZONE)


@pytest.mark.parametrize(
	("value", "expected"),
	[("09:05:07", "09:05:07"), ("09:05:07.250000", "09:05:07.250000"), (timedelta(seconds=5), "00:00:05")],
)
def test_posting_time_rendering(value, expected):
	assert r.render_posting_time(value) == expected


def test_posting_time_out_of_range_is_refused():
	with pytest.raises(ValueError):
		r.render_posting_time(timedelta(hours=24))


def test_posting_date_accepts_a_string_or_datetime():
	assert r.render_posting_date("2026-11-11") == "2026-11-11"
	assert r.render_posting_date(datetime(2026, 11, 11, 3)) == "2026-11-11"


def test_zero_quantity_is_not_negative():
	src = FakeSource(
		[sle("SLE-1", at(1), qty=-0.0000001, bundle="SBB")], bundles={"SBB": [r.RawBundleEntry("B", 0.0)]}
	)
	[row] = wire_rows(report(src))
	assert row["actualQty"] == "0.000000"


# --- RT-1398: untracked Stock Reconciliation rows stored with actual_qty 0 (1.1.0-draft) ----------

_RECO = "Stock Reconciliation"


def reco_sle(name, creation, detail="sri-1", **kw):
	"""A ledger row of a Stock Reconciliation as ERPNext v16 stores an untracked one: actual_qty 0."""
	return sle(
		name, creation, vt=_RECO, vno=kw.pop("vno", "RECO-1"), detail=detail, qty=kw.pop("qty", 0), **kw
	)


@pytest.mark.parametrize(
	("purpose", "qty", "current_qty", "expected"),
	[
		("Opening Stock", 10, 0, "10.000000"),  # bench: Opening Stock 0 -> 10
		("Opening Stock", 12, 10, "2.000000"),  # bench: Opening Stock 10 -> 12
		("Stock Reconciliation", 7, 12, "-5.000000"),  # bench: Stock Reconciliation 12 -> 7
		("Stock Reconciliation", 5, 5, "0.000000"),  # counted equal to the balance: moved nothing
		("Opening Stock", 0.1234565, 0, "0.123456"),  # round half-even to 6 dp
		("Stock Reconciliation", 0, 3.5, "-3.500000"),  # counted zero: all out
	],
)
def test_untracked_reconciliation_reports_qty_minus_current_qty(purpose, qty, current_qty, expected):
	src = FakeSource(
		[reco_sle("SLE-1", at(1))],
		facts={(_RECO, "RECO-1"): r.VoucherFacts(purpose=purpose)},
		items={"sri-1": r.RawReconciliationItem(qty=qty, current_qty=current_qty)},
	)
	[row] = wire_rows(report(src))
	assert row["actualQty"] == expected
	assert _QTY_RE.match(row["actualQty"])
	assert (row["purpose"], row["entryIndex"], row["erpnextBatchRef"]) == (purpose, 0, None)


def test_cancelled_opening_stock_reports_plus_on_the_original_and_minus_on_the_reverse():
	# Bench (v16.51.0, RT-1287 comment 17044, RT-1398): Opening Stock of 5 on an empty position, then
	# cancelled. Both ledger rows are flagged cancelled and name the same voucher row. The original is
	# stored with actual_qty 0 (the rule gives qty - current_qty = +5); the reverse row is stored with
	# actual_qty -5, which the reverse-row rule also reports as -(qty - current_qty) = -5.
	src = FakeSource(
		[
			reco_sle("SLE-ORIG", at(1), is_cancelled=True),
			reco_sle("SLE-REV", at(2), qty=-5, is_cancelled=True),
		],
		items={"sri-1": r.RawReconciliationItem(qty=5, current_qty=0)},
	)
	rows = wire_rows(report(src))
	assert [(x["ledgerEntryRef"], x["isCancelled"], x["actualQty"]) for x in rows] == [
		("SLE-ORIG", True, "5.000000"),
		("SLE-REV", True, "-5.000000"),
	]
	assert src.item_reads == [["sri-1"]]


def test_reconciliation_rows_across_chunks_and_a_resume_at_one_of_them():
	# max_rows=1 reads the ledger in chunks of 2: each chunk reads its own items, and a page that resumes
	# `after` a reconciliation row still reports the next one with its own delta.
	src = FakeSource(
		[
			reco_sle("SLE-1", at(1), detail="sri-1"),
			reco_sle("SLE-2", at(2), detail="sri-2"),
			reco_sle("SLE-3", at(3), detail="sri-3"),
		],
		items={
			"sri-1": r.RawReconciliationItem(qty=10, current_qty=0),
			"sri-2": r.RawReconciliationItem(qty=12, current_qty=10),
			"sri-3": r.RawReconciliationItem(qty=7, current_qty=12),
		},
	)
	after = None
	seen = []
	for _ in range(3):
		rep = report(src, request(after=after, max_rows=1))
		[row] = wire_rows(rep)
		seen.append((row["ledgerEntryRef"], row["actualQty"]))
		after = rep.read_through
	assert seen == [("SLE-1", "10.000000"), ("SLE-2", "2.000000"), ("SLE-3", "-5.000000")]


@pytest.mark.parametrize(
	("qty", "current_qty", "stored_reverse", "original", "reverse"),
	[
		# bench (RT-1401, ERPNext 16.51.0): the reverse row stores the balance before the reconciliation
		(12, 10, 10, "2.000000", "-2.000000"),  # Stock Reconciliation 10 -> 12 cancelled
		(7, 10, 10, "-3.000000", "3.000000"),  # 10 -> 7 cancelled
		(5, 0, -5, "5.000000", "-5.000000"),  # Opening Stock 5 on an empty position cancelled
		(0, 4, 4, "-4.000000", "4.000000"),  # counted zero cancelled
	],
)
def test_cancelled_untracked_reconciliation_pair_is_the_exact_negation(
	qty, current_qty, stored_reverse, original, reverse
):
	src = FakeSource(
		[
			reco_sle("SLE-ORIG", at(1), is_cancelled=True),
			reco_sle("SLE-REV", at(2), qty=stored_reverse, is_cancelled=True),
		],
		items={"sri-1": r.RawReconciliationItem(qty=qty, current_qty=current_qty)},
	)
	rows = wire_rows(report(src))
	assert [x["actualQty"] for x in rows] == [original, reverse]
	assert Decimal(original) == -Decimal(reverse)  # what Backend-Core pairs on (DC-6)


def test_uncancelled_untracked_reconciliation_row_with_its_own_quantity_passes_through():
	# Not expected on v16 (an untracked reconciliation row is stored 0 until cancelled), so it is not guessed.
	src = FakeSource(
		[reco_sle("SLE-1", at(1), qty=4)],
		items={"sri-1": r.RawReconciliationItem(qty=9, current_qty=0)},
	)
	[row] = wire_rows(report(src))
	assert row["actualQty"] == "4.000000"
	assert src.item_reads == []


@pytest.mark.parametrize(
	"kw",
	[
		{"vt": "Stock Entry", "vno": "STE-1", "detail": "sed-1"},  # another voucher type
		{"vt": _RECO, "bundle": "SBB-REV"},  # a tracked reconciliation's reverse row
		{"vt": _RECO, "batch_no": "B1"},  # a legacy batch ledger row
	],
	ids=["other-voucher", "bundle", "batch_no"],
)
def test_other_cancelled_reverse_rows_pass_through(kw):
	src = FakeSource(
		[sle("SLE-REV", at(2), qty=-5, is_cancelled=True, **kw)],
		bundles={"SBB-REV": [r.RawBundleEntry("B1", 5.0)]},
		items={"sri-1": r.RawReconciliationItem(qty=99, current_qty=0)},
	)
	[row] = wire_rows(report(src))
	assert row["actualQty"] == "-5.000000"
	assert src.item_reads == []


@pytest.mark.parametrize("kw", [{"bundle": "SBB-1"}, {"batch_no": "B1"}], ids=["bundle", "batch_no"])
def test_tracked_reconciliation_row_never_uses_the_reconciliation_item(kw):
	src = FakeSource(
		[reco_sle("SLE-1", at(1), **kw)],
		bundles={"SBB-1": [r.RawBundleEntry("B1", -4.0)]},
		items={"sri-1": r.RawReconciliationItem(qty=99, current_qty=0)},
	)
	[row] = wire_rows(report(src))
	assert row["actualQty"] == ("-4.000000" if "bundle" in kw else "0.000000")
	assert src.item_reads == []


def test_batch_entry_rows_keep_the_sign_rule():
	# Bench: tracked reconciliation -4 out then +3 in (ledger sign), and a batch Opening Stock +4, +6
	# on an empty position (ledger row 0, so the entry's own sign).
	src = FakeSource(
		[
			reco_sle("SLE-OUT", at(1), qty=-4, bundle="SBB-OUT"),
			reco_sle("SLE-IN", at(1, 1), qty=3, bundle="SBB-IN"),
			reco_sle("SLE-OPEN", at(2), vno="RECO-2", detail="sri-2", bundle="SBB-OPEN"),
		],
		bundles={
			"SBB-OUT": [r.RawBundleEntry("B1", 4.0)],
			"SBB-IN": [r.RawBundleEntry("B1", 3.0)],
			"SBB-OPEN": [r.RawBundleEntry("B1", 4.0), r.RawBundleEntry("B2", 6.0)],
		},
	)
	assert [x["actualQty"] for x in wire_rows(report(src))] == [
		"-4.000000",
		"3.000000",
		"4.000000",
		"6.000000",
	]


def test_other_voucher_types_with_zero_actual_qty_report_zero_and_read_no_item():
	src = FakeSource([sle("SLE-1", at(1), vt="Stock Entry", vno="STE-1", detail="sed-1", qty=0)])
	[row] = wire_rows(report(src))
	assert row["actualQty"] == "0.000000"
	assert src.item_reads == []


def test_items_are_read_once_per_chunk_for_the_distinct_voucher_rows():
	src = FakeSource(
		[
			reco_sle("SLE-1", at(1), detail="sri-1"),
			reco_sle("SLE-2", at(2), detail="sri-1"),
			reco_sle("SLE-3", at(3), detail="sri-2"),
			sle("SLE-4", at(4)),
		],
		items={
			"sri-1": r.RawReconciliationItem(qty=1, current_qty=0),
			"sri-2": r.RawReconciliationItem(qty=2, current_qty=0),
		},
	)
	assert len(wire_rows(report(src))) == 4
	assert src.item_reads == [["sri-1", "sri-2"]]


@pytest.mark.parametrize(
	("detail", "items"),
	[
		("sri-1", {}),  # the named Stock Reconciliation Item does not exist
		(None, {}),  # the ledger row names no voucher row
		("sri-1", {"sri-1": r.RawReconciliationItem(qty=None, current_qty=4)}),  # blank counted quantity
	],
	ids=["item-missing", "no-detail", "qty-blank"],
)
def test_untracked_reconciliation_row_without_its_quantities_fails_closed(detail, items):
	src = FakeSource([reco_sle("SLE-1", at(1), detail=detail)], items=items)
	with pytest.raises(r.StockImportReadError):
		report(src)


def test_reverse_row_without_its_item_fails_closed():
	src = FakeSource([reco_sle("SLE-REV", at(2), qty=10, is_cancelled=True)], items={})
	with pytest.raises(r.StockImportReadError):
		report(src)


# --- RTV-36: a cancelled batch row whose bundle link ERPNext cleared ----------------------------------


def cancelled_bundle(name, total, *entries):
	return r.RawCancelledBundle(name, Decimal(total), tuple(r.RawBundleEntry(b, q) for b, q in entries))


def group(rows, *bundles, vt="Purchase Receipt"):
	return r.DelinkedGroup(vt, tuple((name, Decimal(q)) for name, q in rows), bundles)


def matched(g):
	return {name: b.name for name, b in r.match_delinked(g).items()}


def delinked(name, creation, **kw):
	return sle(name, creation, is_cancelled=True, is_tracked=True, **kw)


def facts_of(rep):
	return [
		(x["ledgerEntryRef"], x["entryIndex"], (x["erpnextBatchRef"] or {}).get("name"), x["actualQty"])
		for x in wire_rows(rep)
	]


_MIXED = cancelled_bundle("SBB-1", 5, ("B1", 3.0), ("B2", 2.0))
_PAIR = [delinked("SLE-1", at(1), qty=5), delinked("SLE-2", at(2), qty=-5)]


def test_cancelled_receipt_of_several_batches_keeps_its_batches_on_both_rows():
	src = FakeSource(_PAIR, groups=[group([("SLE-1", 5), ("SLE-2", -5)], _MIXED)])
	assert facts_of(report(src)) == [
		("SLE-1", 0, "B1", "3.000000"),
		("SLE-1", 1, "B2", "2.000000"),
		("SLE-2", 0, "B1", "-3.000000"),
		("SLE-2", 1, "B2", "-2.000000"),
	]
	assert src.unmatched == []


def test_a_page_that_ended_inside_the_row_before_its_cancellation_continues_at_the_next_entry():
	src = FakeSource(_PAIR, groups=[group([("SLE-1", 5), ("SLE-2", -5)], _MIXED)])
	after = LedgerKey(r.render_creation(at(1), _ZONE), "SLE-1", 0)
	assert [x[:3] for x in facts_of(report(src, request(after=after)))] == [
		("SLE-1", 1, "B2"),
		("SLE-2", 0, "B1"),
		("SLE-2", 1, "B2"),
	]


def test_an_unmatched_row_keeps_its_own_quantity_and_batch_and_is_noted():
	rows = [
		delinked("SLE-1", at(1), qty=5),
		delinked("SLE-2", at(2), qty=-5, batch_no="B1"),
	]
	src = FakeSource(rows, groups=[group([("SLE-1", 5), ("SLE-2", -5)])])
	assert facts_of(report(src)) == [("SLE-1", 0, None, "5.000000"), ("SLE-2", 0, "B1", "-5.000000")]
	assert src.unmatched == ["SLE-1", "SLE-2"]


def test_only_cancelled_tracked_rows_without_a_bundle_are_looked_up():
	src = FakeSource(
		[
			sle("LIVE", at(1), is_tracked=True, batch_no="B1"),
			sle("LINKED", at(2), is_tracked=True, is_cancelled=True, bundle="SBB-1"),
			sle("UNTRACKED", at(3), is_cancelled=True),
		],
		bundles={"SBB-1": [r.RawBundleEntry("B1", 10.0)]},
	)
	report(src)
	assert src.delinked_reads == []


def test_a_tracked_reconciliation_row_is_never_read_as_an_untracked_item():
	src = FakeSource(
		[reco_sle("SLE-1", at(1), qty=-3, is_cancelled=True, is_tracked=True)],
		items={"sri-1": r.RawReconciliationItem(qty=2, current_qty=3)},
	)
	assert [x["actualQty"] for x in wire_rows(report(src))] == ["-3.000000"]
	assert src.item_reads == []


def test_landed_cost_reposts_share_the_one_bundle():
	rows = [("S1", 5), ("S2", -5), ("S3", 5), ("S4", -5)]
	assert matched(group(rows, _MIXED)) == dict.fromkeys(("S1", "S2", "S3", "S4"), "SBB-1")


def test_equal_and_opposite_reconciliation_bundles_are_told_apart_by_order():
	out = cancelled_bundle("OUT", -18, ("B1", -10.0), ("B2", -8.0))
	in_ = cancelled_bundle("IN", 18, ("B1", 12.0), ("B2", 6.0))
	rows = [("S1", -18), ("S2", 18), ("S3", -18), ("S4", 18)]
	want = {"S1": "OUT", "S2": "IN", "S3": "IN", "S4": "OUT"}
	assert matched(group(rows, out, in_, vt=_RECO)) == want
	assert matched(group(rows, in_, out, vt=_RECO)) == want


def test_reconciliation_rows_of_different_totals_match_by_total():
	bundles = (cancelled_bundle("OUT", -10, ("B1", -10.0)), cancelled_bundle("IN", 12, ("B1", 12.0)))
	rows = [("S1", -10), ("S2", 12), ("S3", -12), ("S4", 10)]
	assert matched(group(rows, *bundles, vt=_RECO)) == {"S1": "OUT", "S2": "IN", "S3": "IN", "S4": "OUT"}


@pytest.mark.parametrize(
	("rows", "bundles", "vt"),
	[
		([("S1", 5), ("S2", -5)], (), "Purchase Receipt"),
		([("S1", 5), ("S2", -5)], (cancelled_bundle("X", 4, ("B1", 4.0)),), "Purchase Receipt"),
		# a reconciliation row posted with no bundle beside one that had a bundle
		([("S1", 5), ("S2", 5), ("S3", -5)], (_MIXED,), _RECO),
		# one sign adds up, the other does not: neither is matched
		([("S1", 5), ("S2", -5), ("S3", -5)], (_MIXED,), _RECO),
		# two bundles of one total with different numbers of entries
		(
			[("S1", 5), ("S2", 5), ("S3", -5), ("S4", -5)],
			(_MIXED, cancelled_bundle("SBB-2", 5, ("B1", 5.0))),
			"Delivery Note",
		),
		# two bundles of one total with different Batches: which row had which is not known
		(
			[("S1", -5), ("S2", -5), ("S3", 5), ("S4", 5)],
			(cancelled_bundle("P2", -5, ("B2", -5.0)), cancelled_bundle("P1", -5, ("B1", -5.0))),
			"Delivery Note",
		),
		([("S1", 0)], (cancelled_bundle("Z", 0),), _RECO),
	],
	ids=["no-bundle", "other-total", "row-without-bundle", "half", "entry-count", "other-batch", "zero"],
)
def test_nothing_is_matched_unless_every_row_of_that_quantity_adds_up(rows, bundles, vt):
	assert matched(group(rows, *bundles, vt=vt)) == {}
