# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-140 — an item that cannot be posted now waits by itself; the items behind it go on (no bench).

The Connector's real run (``poller._posting_tick``) and its real client work against a small Backend-Core that offers,
as the real one does, only what has no outcome yet and lies after the cursor. The clock and the ERP are fakes: ``erp``
says for each document what ERPNext does with it.
"""

import json
import types
from datetime import datetime

import pytest

from retail_tower_erpnext_connector.connector.job_time_limit import JobTimeLimit
from retail_tower_erpnext_connector.connector.posting import transport as t
from retail_tower_erpnext_connector.connector.posting import waiting_items as wi
from retail_tower_erpnext_connector.connector.posting.contracts import ErpnextDocumentRef, OutcomeAckRequest
from retail_tower_erpnext_connector.connector.posting.reasons import FailureKind, to_rejection_reason
from retail_tower_erpnext_connector.connector.tick_summary import TickSummary

from .test_cursor_persistence import poller  # noqa: F401 (a fixture)
from .test_drawer_cash_contracts import movement_wire
from .test_lost_ack import _KINDS
from .test_worker import _good_item

_BODIES = (
	"sale",
	"count",
	"transfer",
	"receipt",
	"purchase_receipt",
	"purchase_invoice",
	"purchase_return",
	"supplier_payment",
	"opening_stock",
)
_MINUTE, _HOUR = 60.0, 3600.0
_FINAL = ("posted", "permanently_rejected", "reconciliation_required")


def _item(number, kind="sale_post", document=None, codes=("TEA",), **bodies):
	"""A work item with what the waiting list reads of it. Its number is its place in the feed."""
	body = "sale" if kind in ("sale_post", "reversal") else {"inventory_count": "count"}.get(kind, kind)
	if kind in ("transfer_dispatch", "transfer_receive"):
		body = "transfer" if kind == "transfer_dispatch" else "receipt"
	lines = [
		types.SimpleNamespace(item_code=c, erpnext_item_ref=types.SimpleNamespace(name=c)) for c in codes
	]
	fields = dict.fromkeys(_BODIES)
	fields[body] = types.SimpleNamespace(lines=lines, receipt_external_id=None, invoice_external_id=None)
	return types.SimpleNamespace(
		work_item_ref=f"w{number}", kind=kind, external_id=document or f"doc{number}", **{**fields, **bodies}
	)


class _Shop:
	"""Backend-Core's feed, ERPNext and the clock, around the Connector's real run."""

	def __init__(self, poller, monkeypatch, items):  # noqa: F811
		self.poller, self.frappe = poller, poller.frappe_stub
		self.now, self.page_size = 1_000_000.0, 50
		self.feed = {int(i.work_item_ref[1:]): i for i in items}
		self.answers, self.tried, self.erp, self.refuse_answer = [], [], {}, {}
		self.in_background = True
		self.rollbacks = []
		self.frappe.db.rollback = lambda: self.rollbacks.append(self.tried[-1])
		self.bundles = {}  # Product Bundle -> the Items inside it
		self.frappe.get_all = self._get_all
		self.seconds = 0  # what one posting takes
		self.errors = []
		self.frappe.log_error = lambda title, message: self.errors.append((title, message))
		info = types.SimpleNamespace(**{n: self.frappe.records.append for n in ("info", "warning", "error")})
		self.frappe.logger = lambda name=None: info
		self.client = t.PostingFeedClient(self, correlation_id="r")
		self.client.pull_postings_raw = self._pull
		monkeypatch.setattr(
			poller, "_ready_posting_path", lambda _rid, _summary: (self.client, self._post_valid)
		)
		monkeypatch.setattr(poller, "_now", lambda: self.now)
		monkeypatch.setattr(poller, "_monotonic", lambda: self.now)
		monkeypatch.setattr(poller, "_job_enqueued_at", lambda: self.started if self.in_background else None)
		monkeypatch.setattr(poller, "_in_background_job", lambda: self.in_background)

	def _get_all(self, doctype, *, filters, pluck):
		if doctype == "Product Bundle":
			return [code for code in filters["new_item_code"][1] if code in self.bundles]
		assert doctype == "Product Bundle Item"
		return [code for bundle in filters["parent"][1] for code in self.bundles[bundle]]

	def _pull(self, since):
		left = [n for n in sorted(self.feed) if n > int(since or 0)]
		page = left[: self.page_size]
		return types.SimpleNamespace(
			items=[self.feed[n] for n in page],
			invalid=(),
			cursor=str(page[-1]) if page else since,
			next_page_token="more" if len(left) > len(page) else None,
		)

	def post(self, path, *, json, headers):
		ref = next(ref for ref in (i.work_item_ref for i in self.feed.values()) if f"/{ref}/" in path)
		status = self.refuse_answer.get(ref)
		if status:
			return types.SimpleNamespace(status=status, headers={}, body={})
		self.answers.append((ref, json["outcome"]))
		if json["outcome"] in _FINAL:
			del self.feed[int(ref[1:])]
		return types.SimpleNamespace(status=201, headers={}, body={})

	def _post_valid(self, item):
		self.tried.append(item.work_item_ref)
		self.now += self.seconds
		does = self.erp.get(item.work_item_ref, "posted")
		if callable(does):
			does = does()
		if isinstance(does, BaseException):
			raise does
		reason = to_rejection_reason(FailureKind.VALIDATION, message="no")
		ack = {
			"posted": lambda: OutcomeAckRequest.posted(ErpnextDocumentRef("Sales Invoice", item.external_id)),
			"no": lambda: OutcomeAckRequest.permanently_rejected(reason),
			"later": lambda: OutcomeAckRequest.failed_transient(),
			"check": lambda: OutcomeAckRequest.reconciliation_required(
				ErpnextDocumentRef("Sales Invoice", item.external_id), reason
			),
		}[does]()
		self.client.ack_outcome(item.work_item_ref, ack, idempotency_key="k")
		return ack.outcome

	def run(self, after=_MINUTE):
		"""One run of the job. Returns what it tried, in order."""
		self.now += after
		self.started = self.now
		self.tried = []
		try:
			self.poller._posting_tick("r", TickSummary("posting", request_id="r"))
		except JobTimeLimit:
			self.tried.append("cut off")
		return self.tried

	@property
	def waiting(self):
		return json.loads(self.frappe.singles.get("posting_waiting_items") or "{}")

	@property
	def cursor(self):
		return self.frappe.singles.get("posting_feed_cursor")


@pytest.fixture
def shop(poller, monkeypatch):  # noqa: F811
	return lambda *items: _Shop(poller, monkeypatch, items)


class TestASlowItem:
	def test_the_items_behind_it_are_posted_from_the_third_run_on(self, shop):
		s = shop(_item(1), _item(2), _item(3))
		s.erp["w1"] = JobTimeLimit()
		assert s.run() == ["w1", "cut off"]
		assert s.run() == ["w1", "cut off"]
		assert s.run() == ["w2", "w3"]
		assert s.answers == [("w2", "posted"), ("w3", "posted")]

	def test_one_cut_is_bad_luck_and_the_item_is_the_first_of_the_next_run(self, shop):
		s = shop(_item(1), _item(2))
		s.erp["w1"] = JobTimeLimit()
		s.run()
		s.erp.clear()
		assert s.run() == ["w1", "w2"]
		assert s.waiting == {} and s.errors == [] and s.cursor == "2"

	def test_it_is_offered_on_every_run_and_tried_after_1_2_4_8_and_8_hours(self, shop):
		s = shop(_item(1))
		s.erp["w1"] = JobTimeLimit()
		s.run(), s.run(), s.run()
		for hours in (1, 2, 4, 8, 8):
			assert s.run(hours * _HOUR - 3 * _MINUTE) == []
			assert s.run(3 * _MINUTE) == ["w1", "cut off"]
			assert s.run() == []  # reads the mark of the run before
		assert s.answers == []

	def test_it_is_tried_after_the_new_items_and_is_posted_once_when_it_fits(self, shop):
		s = shop(_item(1), _item(2))
		s.erp["w1"] = JobTimeLimit()
		s.run(), s.run(), s.run()
		s.feed[3] = _item(3)
		s.erp.clear()
		assert s.run(_HOUR) == ["w3", "w1"]  # after 2 tries; the next one would be before w3
		assert s.answers == [("w2", "posted"), ("w3", "posted"), ("w1", "posted")]
		assert s.waiting == {}
		s.feed[4] = _item(4)
		assert s.run() == ["w4"]
		assert s.cursor == "4"  # nothing waits any more: it moves on

	def test_a_run_that_was_killed_counts_like_one_that_was_cut_off(self, shop):
		class Killed(BaseException):
			"""Nothing after this line runs, as when the worker is killed."""

		s = shop(_item(1), _item(2))
		s.erp["w1"] = Killed()
		for _ in range(2):
			with pytest.raises(Killed):
				s.run()
		assert s.run() == ["w2"]

	def test_the_cursor_stays_before_it_also_over_several_pages(self, shop):
		s = shop(*(_item(n) for n in range(1, 8)))
		s.page_size = 2
		s.erp["w3"] = JobTimeLimit()
		s.run()
		assert s.cursor == "2"
		s.run()
		assert s.run() == ["w4", "w5", "w6", "w7"]
		assert s.cursor == "2"

	def test_two_slow_items_both_wait(self, shop):
		s = shop(_item(1), _item(2), _item(3))
		s.erp.update(w1=JobTimeLimit(), w2=JobTimeLimit())
		for _ in range(4):
			s.run()
		assert s.run() == ["w3"]
		assert set(s.waiting) == {"w1", "w2"}

	def test_a_person_can_see_which_item_it_is(self, shop):
		s = shop(_item(1, "purchase_receipt", "GRN-7"))
		s.erp["w1"] = JobTimeLimit()
		s.run(), s.run(), s.run()
		assert (
			s.waiting["w1"].items()
			>= {"kind": "purchase_receipt", "document": "GRN-7", "reason": "slow"}.items()
		)
		[(title, message)] = s.errors
		assert title == "Retail Tower: purchase_receipt GRN-7 waits" and "Nothing was refused" in message
		assert [r["document"] for r in s.frappe.records if r["event"] == "posting.item.waiting"] == ["GRN-7"]

	def test_without_a_time_limit_every_waiting_item_is_due(self, shop):
		s = shop(_item(1))
		s.erp["w1"] = JobTimeLimit()
		s.run(), s.run(), s.run()
		s.erp.clear()
		s.in_background = False  # a bench console
		assert s.run() == ["w1"]

	def test_a_person_can_post_every_waiting_item_in_one_go(self, shop):
		"""The 55 seconds a scheduled run may take do not count there, not even with many new documents."""
		s = shop(*(_item(n) for n in range(1, 60)))
		s.erp.update(w1=JobTimeLimit(), w2=JobTimeLimit())
		for _ in range(4):
			s.run()
		s.erp.clear()
		for n in range(60, 200):
			s.feed[n] = _item(n)
		s.seconds, s.in_background = 100, False
		assert {"w1", "w2"} <= set(s.run())

	def test_every_second_try_comes_before_the_new_items(self, shop):
		"""It may need nearly the whole limit: at the end of a busy run it would never have it."""
		s = shop(_item(1), _item(2))
		s.erp["w1"] = JobTimeLimit()
		s.run(), s.run(), s.run()
		s.run(_HOUR), s.run()
		s.feed[3] = _item(3)
		assert s.run(2 * _HOUR) == ["w1", "cut off"]
		assert s.run() == ["w3"]

	def test_several_slow_items_due_at_once_do_not_hold_up_the_new_items(self, shop):
		"""As after a night without the server."""
		s = shop(*(_item(n) for n in range(1, 8)))
		entry = {
			"kind": "",
			"document": "",
			"reason": "slow",
			"tries": 3,
			"next_try": "1970-01-02T00:00:00+00:00",
		}
		s.frappe.singles["posting_waiting_items"] = json.dumps({f"w{n}": entry for n in range(1, 7)})
		s.erp.update({f"w{n}": JobTimeLimit() for n in range(1, 7)})
		assert s.run() == ["w1", "cut off"]
		assert s.run()[0] == "w7"

	def test_a_long_backlog_does_not_keep_it_out(self, shop):
		s = shop(*(_item(n) for n in range(1, 2000)))
		s.page_size, s.seconds = 10, 3
		s.erp["w1"] = JobTimeLimit()
		s.run(), s.run(), s.run()
		s.erp.clear()
		assert "w1" not in s.run(_HOUR)
		assert s.run(_HOUR)[-1] == "w1"

	def test_no_further_try_starts_when_the_next_run_is_due(self, shop):
		s = shop(_item(1), _item(2), _item(3))
		s.erp.update(w1=JobTimeLimit(), w2=JobTimeLimit())
		for _ in range(5):
			s.run()
		s.erp.clear()
		s.seconds = 60
		assert s.run(_HOUR) == ["w1"]

	def test_an_ordinary_error_that_took_the_place_of_the_limit_is_still_a_cut(self, shop, monkeypatch):
		s = shop(_item(1), _item(2))
		s.erp["w1"] = RuntimeError("Packet sequence number wrong")
		monkeypatch.setattr(s.poller, "time_limit_reached", lambda: s.erp.get("w1") is not None)
		for _ in range(2):
			with pytest.raises(RuntimeError):
				s.run()
		assert s.run() == ["w2"]

	def test_an_item_backend_core_no_longer_offers_leaves_the_list(self, shop):
		s = shop(_item(1), _item(2))
		s.erp["w1"] = JobTimeLimit()
		s.run(), s.run(), s.run()
		del s.feed[1]
		s.run()
		assert s.waiting == {}

	def test_the_list_survives_a_lost_cache(self, shop):
		s = shop(_item(1), _item(2))
		s.erp["w1"] = JobTimeLimit()
		s.run(), s.run(), s.run()
		s.frappe.cache_values.clear()
		assert s.run() == []

	def test_an_ordinary_failure_of_the_run_is_not_a_cut(self, shop):
		s = shop(_item(1))
		s.erp["w1"] = TimeoutError("Backend-Core is away")
		for _ in range(4):
			with pytest.raises(TimeoutError):
				s.run()
		assert s.waiting == {}


class TestWhatBelongsToAWaitingItem:
	@pytest.fixture
	def slow_first(self, shop):
		def _start(*items):
			s = shop(*items)
			s.erp["w1"] = JobTimeLimit()
			s.run(), s.run()
			return s

		return _start

	def test_a_return_whose_sale_waits_is_not_refused_and_is_posted_after_it(self, slow_first):
		s = slow_first(_item(1, document="S1"), _item(2, "reversal", "S1"), _item(3))
		s.erp["w2"] = "no"
		assert s.run() == ["w2", "w3"]
		assert s.answers == [("w3", "posted")]
		assert s.waiting["w2"]["reason"] == "behind"
		s.erp.clear()
		s.run(_HOUR)
		s.run()
		assert [ref for ref, _ in s.answers[1:]] in (["w2", "w1"], ["w1", "w2"])
		assert s.waiting == {} and s.feed == {}

	@pytest.mark.parametrize("answer", ["no", "later"])
	def test_a_sale_of_goods_whose_receipt_waits_is_not_refused(self, slow_first, answer):
		s = slow_first(_item(1, "purchase_receipt"), _item(2))
		s.erp["w2"] = answer
		s.run()
		assert s.answers == []
		s.erp["w2"] = "posted"  # the goods came another way: it does not have to wait for the receipt
		assert s.run(6 * _MINUTE) == ["w2"]
		assert s.answers == [("w2", "posted")]

	def test_a_sale_that_can_be_posted_does_not_wait_for_the_receipt(self, slow_first):
		s = slow_first(_item(1, "purchase_receipt"), _item(2))
		s.run()
		assert s.answers == [("w2", "posted")]

	def test_a_no_that_has_nothing_to_do_with_it_is_told(self, slow_first):
		s = slow_first(_item(1, "purchase_receipt"), _item(2, codes=("MILK",)), _item(3))
		s.erp["w2"] = "no"
		s.run()
		assert s.answers == [("w2", "permanently_rejected"), ("w3", "posted")]

	def test_a_no_behind_a_slow_sale_of_the_same_goods_is_told(self, slow_first):
		s = slow_first(_item(1), _item(2))
		s.erp["w2"] = "no"
		s.run()
		assert s.answers == [("w2", "permanently_rejected")]

	def test_the_undo_of_what_was_not_told(self, slow_first):
		s = slow_first(_item(1, "purchase_receipt"), _item(2), _item(3))
		s.erp["w2"] = "later"
		s.run()
		assert s.rollbacks == ["w2"]

	def test_a_sale_at_the_other_store_of_a_transfer_that_waits_is_not_refused(self, slow_first):
		"""Backend-Core offers the receipt of the goods there only after the dispatch is posted."""
		s = slow_first(_item(1, "transfer_dispatch"), _item(2))
		s.erp["w2"] = "no"
		s.run()
		assert s.answers == [] and s.waiting["w2"]["reason"] == "behind"

	def test_a_product_bundle_counts_as_the_items_inside_it(self, shop):
		s = shop(
			_item(1, "purchase_receipt"),
			_item(2, codes=("GIFT-BOX",)),
			_item(3, codes=("OTHER-BOX",)),
		)
		s.bundles = {"GIFT-BOX": ["TEA", "CUP"], "OTHER-BOX": ["CUP"]}
		s.erp.update(w1=JobTimeLimit(), w2="no", w3="no")
		s.run(), s.run(), s.run()
		assert s.answers == [("w3", "permanently_rejected")]

	def test_a_count_waits_for_an_earlier_sale_of_a_bundle_with_its_goods(self, shop):
		s = shop(_item(1, codes=("GIFT-BOX",)), _item(2, "inventory_count"))
		s.bundles = {"GIFT-BOX": ["TEA"]}
		s.erp["w1"] = JobTimeLimit()
		s.run(), s.run()
		assert s.run() == []

	def test_after_the_time_limit_nothing_is_put_aside(self, slow_first, monkeypatch):
		s = slow_first(_item(1, "purchase_receipt"), _item(2), _item(3))
		s.erp["w2"] = "later"

		def stop():
			raise JobTimeLimit()

		monkeypatch.setattr(s.poller, "stop_if_reached", stop)
		assert s.run() == ["w2", "cut off"]
		assert "w2" not in s.waiting

	def test_a_document_that_needs_a_person_is_told(self, slow_first):
		s = slow_first(_item(1, "purchase_receipt"), _item(2))
		s.erp["w2"] = "check"
		s.run()
		assert s.answers == [("w2", "reconciliation_required")]

	def test_a_no_to_an_item_before_the_waiting_one_is_told(self, shop):
		s = shop(_item(1), _item(2, "purchase_receipt"))
		s.erp.update(w1=TimeoutError(), w2=JobTimeLimit())
		s.feed.pop(1)
		s.run(), s.run(), s.run()
		s.feed[1] = _item(1)
		s.erp["w1"] = "no"
		s.run()
		assert s.answers == [("w1", "permanently_rejected")]

	def test_a_waiting_item_is_not_compared_with_what_comes_after_it(self, shop):
		s = shop(_item(1, "purchase_receipt"), _item(2, "purchase_receipt"))
		s.refuse_answer["w1"] = 409
		s.erp["w2"] = JobTimeLimit()
		s.run(), s.run(), s.run()
		s.refuse_answer.clear()
		s.erp["w1"] = "no"
		s.run(10 * _MINUTE)
		assert ("w1", "permanently_rejected") in s.answers

	def test_a_count_waits_untried_for_an_earlier_movement_of_its_goods(self, slow_first):
		s = slow_first(
			_item(1), _item(2, "inventory_count"), _item(3, "inventory_count", codes=("MILK",)), _item(4)
		)
		assert s.run() == ["w3", "w4"]
		assert (
			s.waiting["w2"].items() >= {"reason": "behind", "next_try": None}.items()
		)  # a person can see it
		s.erp.clear()
		assert s.run(_HOUR) == ["w1"]
		assert s.run() == ["w2"]

	def test_what_was_behind_an_item_gets_its_turn_right_after_it(self, slow_first):
		s = slow_first(_item(1, "purchase_receipt"), _item(2), _item(3, codes=("MILK",)))
		s.erp.update(w2="no", w3=JobTimeLimit())  # w3 has nothing to do with them, and goes on waiting
		for minutes in (1, 1, 5, 10, 20):  # tried in vain; the last time long before its next try
			s.run(minutes * _MINUTE)
		assert s.waiting["w2"]["tries"] > 2 and "w3" in s.waiting
		s.erp["w1"] = "posted"
		s.erp["w2"] = lambda: "no" if 1 in s.feed else "posted"
		while "w1" not in s.run():
			before = s.waiting["w2"]
		while s.run() == []:
			pass
		assert s.tried[0] == "w2" and datetime.fromisoformat(before["next_try"]).timestamp() > s.now
		assert s.answers == [("w1", "posted"), ("w2", "posted")]

	def test_a_slow_item_is_tried_after_the_other_waiting_ones(self, slow_first):
		s = slow_first(_item(1), _item(2))
		s.refuse_answer["w2"] = 409
		s.run()
		assert s.run(2 * _HOUR) == ["w2", "w1", "cut off"]

	def test_a_waiting_count_whose_time_has_come_still_waits_for_an_earlier_movement(self, shop):
		s = shop(_item(4), _item(5, "inventory_count"))
		entry = {"kind": "", "document": "", "tries": 2, "next_try": "1970-01-02T00:00:00+00:00"}
		s.frappe.singles["posting_waiting_items"] = json.dumps(
			{"w4": {**entry, "reason": "refused"}, "w5": {**entry, "reason": "slow"}}
		)
		s.refuse_answer["w4"] = 409
		assert s.run() == ["w4"]
		s.refuse_answer.clear()
		s.run(_HOUR)
		assert s.answers[0] == ("w4", "posted")

	def test_a_chain_waits_and_is_posted_in_order(self, slow_first):
		"""Receipt, its invoice, the payment of that invoice: the last two are told nothing while the first waits."""
		pay = types.SimpleNamespace(
			allocations=[types.SimpleNamespace(invoice_external_id="INV")], credits=[], lines=[]
		)
		done = lambda ref: lambda: "posted" if ref not in {i.work_item_ref for i in s.feed.values()} else "no"  # noqa: E731
		s = slow_first(
			_item(1, "purchase_receipt"),
			_item(2, "purchase_invoice", "INV"),
			_item(3, "supplier_payment", "PAY", supplier_payment=pay),
		)
		s.erp.update(w2=done("w1"), w3=done("w2"))
		s.run()
		assert s.answers == []
		s.erp["w1"] = "posted"
		s.run(_HOUR)
		s.run(), s.run()
		assert s.answers == [("w1", "posted"), ("w2", "posted"), ("w3", "posted")]


class TestAnAnswerBackendCoreRefuses:
	@pytest.mark.parametrize("status", [409, 404])
	def test_an_item_it_still_offers_is_tried_again_and_posted(self, shop, status):
		"""RTV-129 comment 20996: the cursor moved past it, and it was never offered again."""
		s = shop(_item(1), _item(2))
		s.refuse_answer["w1"] = status
		assert s.run() == ["w1", "w2"]
		s.refuse_answer.clear()
		assert s.run() == []
		assert s.run(5 * _MINUTE) == ["w1"]
		assert s.answers == [("w2", "posted"), ("w1", "posted")]
		assert s.waiting == {} and s.errors == []

	def test_an_item_it_has_an_outcome_for_is_not_tried_again(self, shop):
		s = shop(_item(1), _item(2))
		s.refuse_answer["w1"] = 409
		s.run()
		del s.feed[1]
		assert s.run() == []
		assert s.waiting == {} and s.errors == []

	def test_a_waiting_item_that_fails_the_run_does_not_fail_the_next_ones(self, shop):
		s = shop(_item(1), _item(2))
		s.refuse_answer["w1"] = 409
		s.run()
		s.refuse_answer["w1"] = 400
		with pytest.raises(t.UnexpectedAckStatus):
			s.run(6 * _MINUTE)
		assert s.rollbacks == ["w1", "w1"]  # nothing half done is saved with the list
		s.feed[3] = _item(3)
		assert s.run() == ["w3"]

	def test_one_refused_again_and_again_is_named(self, shop):
		s = shop(_item(1), _item(2))
		s.refuse_answer["w1"] = 409
		s.run(), s.run(6 * _MINUTE)
		assert len(s.errors) == 1 and "doc1 waits" in s.errors[0][0]


@pytest.mark.parametrize("kind", _KINDS)
def test_every_real_kind_names_its_goods_and_documents(kind):
	item = _KINDS[kind][2]()
	assert item.external_id in wi.documents(item)
	assert bool(wi.item_codes(item)) == (kind not in ("supplier_payment", "opening_ledger"))


def test_a_real_sale_names_its_goods():
	assert wi.item_codes(t.PostingWorkItem.from_wire(_good_item("A"))) == {"ITEM-A"}


def test_a_payment_and_a_purchase_return_name_the_documents_they_belong_to():
	assert len(wi.documents(_KINDS["supplier_payment"][2]())) > 1
	assert len(wi.documents(_KINDS["purchase_return"][2]())) > 1


def test_drawer_cash_holds_back_no_other_document():
	"""RTV-111: it moves money only, so ERPNext's "no" to a sale behind it is a real "no"."""
	waiting = wi.WaitingItems({}, save=lambda entries: None, now=lambda: 0.0, time_limited=True)
	drawer = t.PostingWorkItem.from_wire(movement_wire())
	assert wi.item_codes(drawer) == frozenset() and wi.documents(drawer) == {drawer.external_id}
	waiting.wait(drawer)
	no = OutcomeAckRequest.permanently_rejected(to_rejection_reason(FailureKind.VALIDATION, message="no"))
	assert not waiting.withholds(t.PostingWorkItem.from_wire(_good_item("A")), no)
