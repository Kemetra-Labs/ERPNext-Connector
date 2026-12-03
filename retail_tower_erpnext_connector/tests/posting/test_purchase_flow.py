# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1692 — the ``purchase_receipt`` leg against a fake ERP port (no frappe, no bench).

Covered here: the native Purchase Receipt at the Retail Tower unit cost, the whole-receipt refusals (one bad
line, Item, unit, warehouse or currency refuses everything and nothing is posted), Draft-aware idempotency by
provenance, the duplicate-key race and the Stock Ledger read-back. The real-ERPNext behaviour (the FIFO layer
at that cost) is proven by the bench test, not here.
"""

from __future__ import annotations

import pytest

from retail_tower_erpnext_connector.connector.posting import contracts as c
from retail_tower_erpnext_connector.connector.posting import purchase_flow as pf
from retail_tower_erpnext_connector.connector.posting import purchase_posting as pp
from retail_tower_erpnext_connector.connector.posting.count_flow import SiteStamp
from retail_tower_erpnext_connector.connector.posting.idempotency import IdempotencyConflict, key_for
from retail_tower_erpnext_connector.connector.posting.uom import UomMap

from .test_purchase_contracts import RECEIPT, receipt_wire

_UOMS = UomMap({"Nos": "Nos", "Box": "Box"})
_CAIRO = "Africa/Cairo"
_WH = "Store 1 - RT"
_ITEM = "TEA-100"
_SUPPLIER = "Nile Foods"
_DOC = "MAT-PRE-2026-00007"


class _Client:
	def __init__(self) -> None:
		self.acks: list[tuple[str, dict, str | None]] = []

	def ack_outcome(self, ref, ack, *, idempotency_key=None):
		self.acks.append((ref, ack.to_wire(), idempotency_key))

	@property
	def last(self) -> dict:
		return self.acks[-1][1]


class _Store:
	"""The IdempotencyStore contract: the same ref again is a no-op, a different ref for the key conflicts."""

	def __init__(self) -> None:
		self.recorded: dict = {}

	def get_document_ref(self, key):
		return self.recorded.get(key)

	def record_posted(self, key, ref):
		incumbent = self.recorded.get(key)
		if incumbent is not None and incumbent != ref:
			raise IdempotencyConflict(key, incumbent, ref)
		self.recorded[key] = ref


class _Port:
	def __init__(self) -> None:
		self.ready = True
		self.currency = "EGP"
		self.precision = 2
		self.facts = {_ITEM: pf.PurchaseItemFacts(True, "Nos")}
		self.wh_problem: str | None = None
		self.docs: list[pf.ExistingPurchase] = []
		self.docs_after_duplicate: list[pf.ExistingPurchase] = []
		self.ledger = [pf.StockLedgerRow(_ITEM, _WH, "12", "8.75")]
		self.submitted: list[dict] = []
		self.submit_error: Exception | None = None
		self.read_back_error: Exception | None = None
		self.commits = 0
		self.suppliers: list[c.PurchaseSupplier] = []

	def indexes_ready(self):
		return self.ready

	def company(self):
		return "RT Co"

	def company_currency(self, company):
		return self.currency

	def rate_precision(self, currency):
		return self.precision

	def item_facts(self, codes):
		return {k: v for k, v in self.facts.items() if k in codes}

	def warehouse_problem(self, warehouse, company):
		return self.wh_problem

	def ensure_supplier(self, supplier):
		self.suppliers.append(supplier)
		return _SUPPLIER

	def existing_documents(self, doctype, source_system, external_id):
		assert doctype == pf.PURCHASE_RECEIPT
		return list(self.docs)

	def submit(self, payload):
		if self.submit_error is not None:
			self.docs = self.docs_after_duplicate
			raise self.submit_error
		self.submitted.append(payload)
		return _DOC

	def read_back(self, doctype, name):
		if self.read_back_error is not None:
			raise self.read_back_error
		return list(self.ledger)

	def commit(self):
		self.commits += 1


def _work_item(mutate=None) -> c.PostingWorkItem:
	wire = receipt_wire()
	if mutate:
		mutate(wire)
	return c.PostingWorkItem.from_wire(wire)


def _run(port: _Port, item: c.PostingWorkItem | None = None, store: _Store | None = None):
	client = _Client()
	store = store or _Store()
	outcome = pp.post_purchase_work_item(
		item or _work_item(), client=client, store=store, port=port, site_tz=_CAIRO, uom_map=_UOMS
	)
	return outcome, client, store


def _existing(docstatus=1, **kw) -> pf.ExistingPurchase:
	base = {
		"name": _DOC,
		"docstatus": docstatus,
		"supplier": _SUPPLIER,
		"posting_date": "2026-12-03",
		"posting_time": "12:00:00",
		"rows": (pf.PurchaseRow(_ITEM, "12", "8.75", _WH),),
	}
	base.update(kw)
	return pf.ExistingPurchase(**base)


class TestHappyPath:
	def test_posts_one_purchase_receipt_at_the_unit_cost_and_acks_posted(self):
		port = _Port()
		outcome, client, store = _run(port)
		assert outcome == "posted"
		assert client.last["outcome"] == "posted"
		assert client.last["documentRef"] == {"doctype": "Purchase Receipt", "name": _DOC}
		assert port.commits == 1  # durable before Backend-Core hears of it
		(doc,) = port.submitted
		assert (doc["supplier"], doc["company"], doc["currency"]) == (_SUPPLIER, "RT Co", "EGP")
		assert (doc["posting_date"], doc["posting_time"]) == (
			"2026-12-03",
			"12:00:00.000000",
		)  # 10:00Z in Cairo
		assert doc["ignore_pricing_rule"] == 1 and doc["set_posting_time"] == 1
		assert (doc["taxes"], doc["taxes_and_charges"]) == ([], "")  # a receipt carries no VAT
		assert (doc["rt_source_system"], doc["rt_external_id"]) == (
			"retail-tower",
			f"goods_receipt:{RECEIPT}",
		)
		(row,) = doc["items"]
		assert (row["item_code"], row["qty"], row["rate"], row["price_list_rate"]) == (
			_ITEM,
			"12",
			"8.75",
			"8.75",
		)
		assert (row["warehouse"], row["uom"], row["stock_uom"]) == (_WH, "Nos", "Nos")
		assert row["rt_line_ref"]
		assert store.recorded[key_for(_work_item())].name == _DOC

	def test_the_supplier_is_mirrored_before_the_lookup(self):
		port = _Port()
		_run(port)
		(supplier,) = port.suppliers
		assert supplier.name == "Nile Foods"

	def test_an_idempotency_conflict_on_record_still_acks_posted(self):
		store = _Store()
		item = _work_item()
		incumbent = c.ErpnextDocumentRef(doctype="Purchase Receipt", name="MAT-PRE-2026-00001")
		store.recorded[key_for(item)] = incumbent  # another worker recorded the key first
		outcome, _, _ = _run(_Port(), item, store=store)
		assert outcome == "posted"
		assert store.recorded[key_for(item)] == incumbent  # never overwritten


class TestRefusals:
	def _rejected(self, port, item=None):
		outcome, client, _ = _run(port, item)
		assert outcome == "permanently_rejected"
		assert port.submitted == []
		return client.last["reason"]

	def test_an_external_id_that_is_not_the_receipt_key_is_refused(self):
		def mutate(w):
			w["externalId"] = "goods_receipt:0192f0aa-0000-7000-8000-0000000000ff"

		reason = self._rejected(_Port(), _work_item(mutate))
		assert reason["message"].startswith("invalid_shape")

	def test_a_duplicate_line_ref_is_refused(self):
		def mutate(w):
			w["purchaseReceipt"]["lines"].append(dict(w["purchaseReceipt"]["lines"][0]))

		assert self._rejected(_Port(), _work_item(mutate))["message"].startswith("invalid_shape")

	def test_a_foreign_currency_is_refused(self):
		port = _Port()
		port.currency = "USD"
		assert self._rejected(port)["message"].startswith("currency_mismatch")

	@pytest.mark.parametrize(
		"facts, code, category",
		[
			(None, "unmapped_item", "unmapped_item"),
			(pf.PurchaseItemFacts(False), "unmapped_item", "unmapped_item"),
			(pf.PurchaseItemFacts(True, "Nos", is_stock_item=False), "not_a_stock_item", "validation"),
			(pf.PurchaseItemFacts(True, "Nos", has_batch_no=True), "tracked_item_unsupported", "validation"),
			(pf.PurchaseItemFacts(True, "Nos", has_serial_no=True), "tracked_item_unsupported", "validation"),
			(pf.PurchaseItemFacts(True, "Box"), "uom_mismatch", "validation"),
		],
	)
	def test_one_bad_item_refuses_the_whole_receipt(self, facts, code, category):
		port = _Port()
		port.facts = {} if facts is None else {_ITEM: facts}
		reason = self._rejected(port)
		assert reason["category"] == category
		assert reason["message"].startswith(code)

	def test_a_unit_outside_the_uom_map_is_refused(self):
		def mutate(w):
			w["purchaseReceipt"]["lines"][0]["unit"] = "Crate"

		assert self._rejected(_Port(), _work_item(mutate))["message"].startswith("uom_mismatch")

	def test_a_cost_finer_than_the_site_rate_precision_is_refused_not_rounded(self):
		def mutate(w):
			w["purchaseReceipt"]["lines"][0]["unitCost"] = "8.7525"

		assert self._rejected(_Port(), _work_item(mutate))["message"].startswith("cost_precision")

	def test_trailing_zeros_do_not_count_as_precision(self):
		def mutate(w):
			w["purchaseReceipt"]["lines"][0]["unitCost"] = "8.7500"

		outcome, _, _ = _run(_Port(), _work_item(mutate))
		assert outcome == "posted"

	def test_a_warehouse_problem_is_refused(self):
		port = _Port()
		port.wh_problem = "belongs to another Company"
		assert self._rejected(port)["message"].startswith("unmapped_bucket")


class TestTransient:
	def test_no_unique_index_pauses_without_posting(self):
		port = _Port()
		port.ready = False
		outcome, client, _ = _run(port)
		assert outcome == "failed_transient" and port.submitted == []
		assert client.acks[0][2].startswith(f"{_work_item().work_item_ref}:failed_transient")

	def test_a_transient_port_failure_acks_transient(self):
		port = _Port()
		port.submit_error = pf.PurchaseTransient("lock wait")
		outcome, _, _ = _run(port)
		assert outcome == "failed_transient"

	def test_a_draft_in_flight_is_never_resubmitted(self):
		port = _Port()
		port.docs = [_existing(0, in_flight=True)]
		outcome, _, _ = _run(port)
		assert outcome == "failed_transient" and port.submitted == []


class TestExisting:
	def test_a_matching_submitted_receipt_is_echoed_after_a_fresh_read_back(self):
		port = _Port()
		port.docs = [_existing()]
		outcome, client, _ = _run(port)
		assert outcome == "posted" and port.submitted == []
		assert client.last["documentRef"]["name"] == _DOC

	def test_an_echo_whose_ledger_differs_is_reconciled(self):
		port = _Port()
		port.docs = [_existing()]
		port.ledger = [pf.StockLedgerRow(_ITEM, _WH, "12", "9.00")]
		outcome, client, _ = _run(port)
		assert outcome == "reconciliation_required"
		assert "existing document" in client.last["reason"]["message"]

	@pytest.mark.parametrize(
		"doc, why",
		[
			(_existing(supplier="Other Co"), "supplier"),
			(_existing(posting_date="2026-12-02"), "stamped"),
			(_existing(rows=(pf.PurchaseRow(_ITEM, "11", "8.75", _WH),)), "rows differ"),
			(_existing(2), "cancelled"),
			(_existing(0, failure="negative stock"), "Draft"),
		],
	)
	def test_a_different_cancelled_or_stuck_document_is_reconciled_never_reposted(self, doc, why):
		port = _Port()
		port.docs = [doc]
		outcome, client, _ = _run(port)
		assert outcome == "reconciliation_required" and port.submitted == []
		assert why in client.last["reason"]["message"]

	def test_two_submitted_documents_with_one_key_are_reconciled(self):
		port = _Port()
		port.docs = [_existing(), _existing(name="MAT-PRE-2026-00008")]
		outcome, _, _ = _run(port)
		assert outcome == "reconciliation_required"


class TestRaceAndVerification:
	def test_a_duplicate_key_on_submit_reclassifies_and_echoes(self):
		port = _Port()
		port.submit_error = pf.PurchaseDuplicateProvenance("unique_rt_pr_provenance")
		port.docs_after_duplicate = [_existing()]
		outcome, _, _ = _run(port)
		assert outcome == "posted"

	def test_a_duplicate_key_with_nothing_found_is_transient(self):
		port = _Port()
		port.submit_error = pf.PurchaseDuplicateProvenance("unique_rt_pr_provenance")
		outcome, _, _ = _run(port)
		assert outcome == "failed_transient"

	@pytest.mark.parametrize(
		"ledger, why",
		[
			([pf.StockLedgerRow(_ITEM, _WH, "10", "8.75")], "moved 10"),
			([pf.StockLedgerRow(_ITEM, _WH, "12", "8.70")], "12 at 8.70"),
			(
				[pf.StockLedgerRow(_ITEM, _WH, "10", "8.75"), pf.StockLedgerRow(_ITEM, _WH, "2", "9.00")],
				"moved 10 at 8.75",
			),
			([], "no Stock Ledger Entry"),
			(
				[pf.StockLedgerRow(_ITEM, _WH, "12", "8.75"), pf.StockLedgerRow("X", _WH, "1", "1")],
				"unexpected",
			),
		],
	)
	def test_a_ledger_that_is_not_the_intent_is_reconciled_never_posted(self, ledger, why):
		port = _Port()
		port.ledger = ledger
		outcome, client, store = _run(port)
		assert outcome == "reconciliation_required"
		assert why in client.last["reason"]["message"]
		assert client.last["documentRef"]["name"] == _DOC
		assert store.recorded == {}

	def test_an_unexpected_failure_after_submit_is_reconciled(self):
		port = _Port()
		port.read_back_error = RuntimeError("boom")
		outcome, client, _ = _run(port)
		assert outcome == "reconciliation_required"
		assert "after the document was submitted" in client.last["reason"]["message"]

	def test_an_unexpected_failure_before_submit_is_rejected(self):
		port = _Port()
		port.submit_error = RuntimeError("boom")
		outcome, client, _ = _run(port)
		assert outcome == "permanently_rejected"
		assert client.last["reason"]["category"] == "other"


class TestRules:
	def test_the_stamp_is_the_business_date_at_the_recorded_local_time(self):
		assert pf.posting_stamp("2026-12-03", "2026-12-03T10:00:00Z", _CAIRO) == SiteStamp(
			"2026-12-03", "12:00:00.000000"
		)

	def test_a_recorded_time_on_another_day_stamps_the_end_of_the_business_date(self):
		assert pf.posting_stamp("2026-12-02", "2026-12-03T10:00:00Z", _CAIRO) == SiteStamp(
			"2026-12-02", "23:59:59.000000"
		)

	def test_a_kind_that_is_not_a_purchase_kind_is_a_programming_error(self):
		import dataclasses

		with pytest.raises(ValueError):
			pp.post_purchase_work_item(
				dataclasses.replace(_work_item(), kind="sale_post"),
				client=_Client(),
				store=_Store(),
				port=_Port(),
				site_tz=_CAIRO,
				uom_map=_UOMS,
			)

	def test_the_purchase_kinds_key_on_their_external_id(self):
		item = _work_item()
		assert key_for(item) == ("retail-tower", f"goods_receipt:{RECEIPT}")


def test_the_receipt_read_back_compares_quantity_at_each_cost():
	rows = (pf.PurchaseRow(_ITEM, "1", "10", _WH), pf.PurchaseRow(_ITEM, "9", "20", _WH))
	split = [pf.StockLedgerRow(_ITEM, _WH, "9", "10"), pf.StockLedgerRow(_ITEM, _WH, "1", "20")]
	same = [pf.StockLedgerRow(_ITEM, _WH, "9", "20"), pf.StockLedgerRow(_ITEM, _WH, "1", "10")]
	assert "moved 9 at 10" in pf.receipt_verification_problem(rows, split)
	assert pf.receipt_verification_problem(rows, same) is None
