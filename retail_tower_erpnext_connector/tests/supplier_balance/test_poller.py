# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-42 — the supplier balance tick against a frappe stand-in (the RT-39 / RT-71 pattern).

The SQL of ``frappe_glue`` is proven on a bench (``tests/test_purchase_receipt_db.py``).
"""

from __future__ import annotations

import importlib
import signal
import sys
import types
from datetime import UTC, datetime, timedelta

import pytest

from retail_tower_erpnext_connector.connector.supplier_balance import transport

from .test_reader_and_transport import BOOKS_WIRE, REF, _Source, request

_POLLER = "retail_tower_erpnext_connector.connector.supplier_balance.poller"
_GLUE = "retail_tower_erpnext_connector.connector.supplier_balance.frappe_glue"
_NOW = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)


class _Logger:
	def __init__(self):
		self.events = []

	def __getattr__(self, level):
		return lambda record: self.events.append((level, record["event"]))


class _Cache:
	def __init__(self):
		self.values = {}

	def get_value(self, key):
		return self.values.get(key)

	def set_value(self, key, value, expires_in_sec=None):
		self.values[key] = value


class _Client:
	def __init__(self, answers, wanted):
		self.answers, self.wanted, self.sent = list(answers), wanted, []

	def pull_request(self):
		return self.wanted

	def report(self, ref, body):
		self.sent.append(body)
		return transport.ReportResult(*self.answers.pop(0))


class _Bench:
	"""One poller module with its frappe, ERPNext source and Backend-Core replaced."""

	def __init__(self, monkeypatch):
		self.log, self.cache, self.order, self.pauses = _Logger(), _Cache(), [], []
		self.now = _NOW
		frappe = types.ModuleType("frappe")
		frappe.logger = lambda _name: self.log
		frappe.cache = lambda: self.cache
		monkeypatch.setitem(sys.modules, "frappe", frappe)
		for name in (_POLLER, _GLUE):
			monkeypatch.delitem(sys.modules, name, raising=False)
		self.poller = importlib.import_module(_POLLER)
		self.source = _Source()
		self.source.open_snapshot = lambda: self.order.append("open")
		self.source.close_snapshot = lambda: self.order.append("close")
		monkeypatch.setattr(self.poller, "FrappeBalanceSource", lambda: self.source)
		monkeypatch.setattr(self.poller, "utc_now", lambda: self.now)
		monkeypatch.setattr(self.poller, "_sleep", self.pauses.append)
		self.captured = []
		monkeypatch.setattr(self.poller, "capture_tick_error", lambda exc, **_kw: self.captured.append(exc))
		self._monkeypatch = monkeypatch

	def tick(self, *answers, wanted=None):
		client = _Client(answers, wanted if wanted is not None else request())
		self._monkeypatch.setattr(self.poller, "_build_client", lambda _rid: client)
		self.poller.run_supplier_balance_poll()
		return client.sent


@pytest.fixture
def bench(monkeypatch):
	yield _Bench(monkeypatch)
	for name in (_POLLER, _GLUE):
		sys.modules.pop(name, None)


def test_a_wanted_reading_is_read_in_one_snapshot_and_reported(bench):
	(body,) = bench.tick(("recorded",))
	assert body["outcome"] == "completed" and body["readAt"] == "2026-12-23T10:00:00.000Z"
	assert bench.order == ["open", "close"]
	assert bench.log.events == [("info", "supplier_balance.report.recorded")]


def test_nothing_wanted_reads_nothing(bench):
	class _Idle(_Client):
		def pull_request(self):
			return None

	client = _Idle([], None)
	bench._monkeypatch.setattr(bench.poller, "_build_client", lambda _rid: client)
	bench.poller.run_supplier_balance_poll()
	assert (client.sent, bench.order, bench.log.events) == ([], [], [])


def test_an_expired_request_is_dropped(bench):
	bench.now = _NOW + timedelta(minutes=5)
	assert bench.tick() == [] and bench.order == []


def test_a_failed_read_is_reported_and_the_snapshot_closed(bench):
	def broken(_limit):
		raise RuntimeError("lost connection")

	bench.source.open_documents = broken
	(body,) = bench.tick(("recorded",))
	assert body == {
		"outcome": "failed",
		"failureCode": "read_failed",
		"observedAt": "2026-12-23T10:00:00.000Z",
	}
	assert bench.order == ["open", "close"] and len(bench.captured) == 1


@pytest.mark.parametrize("answer, code", [("invalid", "read_failed"), ("too_large", "result_too_large")])
def test_a_refused_body_is_followed_by_a_typed_failure(bench, answer, code):
	first, second = bench.tick((answer, "x"), ("recorded",))
	assert first["outcome"] == "completed"
	assert (second["outcome"], second["failureCode"]) == ("failed", code)


def test_a_request_closed_by_backend_core_is_never_worked_on_again(bench):
	assert len(bench.tick(("settled", "idempotency_key_conflict"))) == 1
	assert bench.tick() == []
	other = request(requestRef="99999999-9999-4999-8999-999999999999")
	assert len(bench.tick(("recorded",), wanted=other)) == 1
	assert REF in bench.cache.values.values()


def test_a_busy_backend_core_gets_the_same_body_again_after_a_short_pause(bench):
	first, second = bench.tick(("busy", "", 60), ("recorded",))
	assert first == second and bench.pauses == [30]


def test_busy_is_given_up_after_a_few_sends_and_tried_next_tick(bench):
	assert len(bench.tick(*[("busy", "", 1)] * 4)) == 4
	assert bench.log.events == [("error", "supplier_balance.report.not_recorded")]
	assert bench.cache.values == {}


def test_no_repeat_starts_past_the_budget(bench):
	clock = iter([0, 100, 199])  # the tick starts, then after each busy answer
	bench._monkeypatch.setattr(bench.poller, "_clock", lambda: next(clock))
	assert len(bench.tick(("busy", "", 2), ("busy", "", 2))) == 2 and bench.pauses == [2]


def test_a_missing_configuration_skips_the_tick(bench):
	def unset(_rid):
		raise ValueError("dp2_base_url and dp2_token are required")

	bench._monkeypatch.setattr(bench.poller, "_build_client", unset)
	bench.poller.run_supplier_balance_poll()
	assert bench.log.events == [("warning", "supplier_balance.poll.skipped")]


WITH_BOOKS = {"includeBooks": True}


def test_the_books_are_read_in_the_same_snapshot_and_only_when_asked(bench):
	bench.source.books = lambda checks: bench.order.append("books") or _Source().books(checks)
	totals = bench.source.supplier_totals
	bench.source.supplier_totals = lambda limit: bench.order.append("balances") or totals(limit)
	(plain,) = bench.tick(("recorded",))
	assert "books" not in plain and bench.order == ["open", "balances", "close"]
	(body,) = bench.tick(("recorded",), wanted=request(**WITH_BOOKS))
	assert (body["outcome"], body["books"]) == ("completed", BOOKS_WIRE)
	assert bench.order[3:] == ["open", "balances", "books", "close"]


@pytest.mark.parametrize("answer", [True, False])
def test_the_checks_are_sent_only_to_a_backend_core_that_asked_for_them(bench, answer):
	bench.source.immutable = answer
	(body,) = bench.tick(("recorded",), wanted=request(**WITH_BOOKS, includeBooksChecks=True))
	assert body["books"] == {**BOOKS_WIRE, "immutableLedger": answer, "emptyBooksCheck": True}
	(body,) = bench.tick(("recorded",), wanted=request(**WITH_BOOKS))
	assert body["books"] == BOOKS_WIRE
	(body,) = bench.tick(("recorded",), wanted=request(includeBooksChecks=True))
	assert "books" not in body


def test_books_that_cannot_be_read_never_cost_the_reading(bench):
	def broken(_checks):
		raise RuntimeError("no such table")

	bench.source.books = broken
	(body,) = bench.tick(("recorded",), wanted=request(**WITH_BOOKS))
	assert body["outcome"] == "completed" and "books" not in body
	assert len(bench.captured) == 1 and bench.order == ["open", "close"]
	assert bench.log.events[0] == ("error", "supplier_balance.books.left_out")


@pytest.mark.parametrize(
	"over",
	[
		RuntimeError(1969, "Query execution was interrupted (max_statement_time exceeded)"),
		TimeoutError("the time limit shared by these queries is over"),
	],
)
def test_a_ledger_too_large_for_the_time_limit_leaves_the_books_out_without_an_alert(bench, over):
	def slow(_checks):
		raise over

	bench.source.books = slow
	(body,) = bench.tick(("recorded",), wanted=request(**WITH_BOOKS))
	assert body["outcome"] == "completed" and "books" not in body
	assert bench.captured == []
	assert bench.log.events[0] == ("warning", "supplier_balance.books.left_out")


@pytest.mark.parametrize(
	"wanted, code", [({"currencyCode": "USD"}, "read_failed"), ({"maxRows": 1}, "result_too_large")]
)
def test_a_failed_reading_still_carries_the_books(bench, wanted, code):
	(body,) = bench.tick(("recorded",), wanted=request(**WITH_BOOKS, **wanted))
	assert (body["outcome"], body["failureCode"], body["books"]) == ("failed", code, BOOKS_WIRE)


@pytest.mark.parametrize("answer", ["invalid", "too_large"])
def test_a_backend_core_that_refuses_the_books_gets_the_same_reading_without_them(bench, answer):
	first, second = bench.tick((answer, "refused"), ("recorded",), wanted=request(**WITH_BOOKS))
	assert first.pop("books") == BOOKS_WIRE
	assert second == first
	first, second, third = bench.tick(("invalid",), ("invalid",), ("recorded",), wanted=request(**WITH_BOOKS))
	assert (second["outcome"], third["failureCode"]) == ("completed", "read_failed")


WITH_LOOK = {"openingSourceSystem": "retail-tower"}
LOOK_WIRE = [
	{
		"externalId": f"opening_stock:{REF}",
		"doctype": "Stock Reconciliation",
		"name": "retail-tower",
		"state": "submitted",
	}
]


@pytest.mark.parametrize("wanted, outcome", [({}, "completed"), ({"currencyCode": "USD"}, "failed")])
def test_the_opening_documents_ride_on_every_report_that_asked(bench, wanted, outcome):
	(body,) = bench.tick(("recorded",), wanted=request(**WITH_LOOK, **wanted))
	assert (body["outcome"], body["openingDocuments"]) == (outcome, LOOK_WIRE)
	assert "books" not in body
	(plain,) = bench.tick(("recorded",))
	assert "openingDocuments" not in plain


def test_opening_documents_that_cannot_be_read_cost_neither_the_books_nor_the_reading(bench):
	def too_many(_source):
		raise bench.poller.TooManyOpeningDocuments("more than 5000")

	bench.source.opening_documents = too_many
	(body,) = bench.tick(("recorded",), wanted=request(**WITH_LOOK, **WITH_BOOKS))
	assert (body["outcome"], body["books"]) == ("completed", BOOKS_WIRE) and "openingDocuments" not in body
	assert bench.captured == []
	assert bench.log.events[0] == ("warning", "supplier_balance.opening_documents.left_out")


def test_a_backend_core_that_refuses_the_opening_documents_gets_the_balances_alone(bench):
	first, second = bench.tick(("invalid", "x"), ("recorded",), wanted=request(**WITH_LOOK, **WITH_BOOKS))
	assert first.pop("openingDocuments") == LOOK_WIRE and first.pop("books") == BOOKS_WIRE
	assert second == first


@pytest.mark.parametrize("part", ["open_documents", "books"])
def test_the_job_time_limit_ends_the_tick_without_a_report(bench, part):
	"""RTV-138: the limit is not a failed read, and nothing is sent after it."""

	class QueueTimeout(Exception):
		pass

	def on_alarm(_signum, _frame):
		raise QueueTimeout("the job's time is up")

	def limit_reached(*_args):
		signal.raise_signal(signal.SIGALRM)

	setattr(bench.source, part, limit_reached)
	before = signal.signal(signal.SIGALRM, on_alarm)
	client = _Client([], request(**WITH_BOOKS))
	bench._monkeypatch.setattr(bench.poller, "_build_client", lambda _rid: client)
	try:
		with pytest.raises(QueueTimeout):
			bench.poller.run_supplier_balance_poll()
	finally:
		signal.signal(signal.SIGALRM, before)
	assert client.sent == [] and bench.order == ["open", "close"]
