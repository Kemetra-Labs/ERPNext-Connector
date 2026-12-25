# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-147 — the item setup tick against a frappe stand-in. ``frappe_glue`` is proven on a bench
(``tests/test_item_setup_db.py``)."""

from __future__ import annotations

import importlib
import signal
import sys
import types
from datetime import UTC, datetime, timedelta

import pytest

from retail_tower_erpnext_connector.connector.item_setup import transport

from .test_item_setup import OTHER, PRODUCT, REF, Port, request, site

_PACKAGE = "retail_tower_erpnext_connector.connector.item_setup"
_MODULES = (f"{_PACKAGE}.poller", f"{_PACKAGE}.frappe_glue")
_SCHEMA = "retail_tower_erpnext_connector.connector.schema"
_NOW = datetime(2026, 12, 25, 10, 1, tzinfo=UTC)
FAILED = {"outcome": "failed", "observedAt": "2026-12-25T10:01:00.000Z"}


class _Logger:
	def __init__(self):
		self.events = []

	def __getattr__(self, level):
		return lambda record: self.events.append((level, record["event"]))


class _Client:
	def __init__(self, answers, wanted):
		self.answers, self.wanted, self.sent = list(answers), wanted, []

	def pull_request(self):
		return self.wanted

	def report(self, ref, body):
		assert ref == self.wanted.request_ref
		self.sent.append(body)
		return transport.ReportResult(*self.answers.pop(0))


class _Bench:
	def __init__(self, monkeypatch):
		self.log, self.settled, self.pauses, self.captured, self.rollbacks = _Logger(), {}, [], [], 0
		self.now, self.port, self._monkeypatch = _NOW, Port(), monkeypatch
		frappe = types.ModuleType("frappe")
		frappe.logger = lambda _name: self.log
		frappe.cache = lambda: types.SimpleNamespace(
			get_value=self.settled.get,
			set_value=lambda key, value, expires_in_sec=None: self.settled.update({key: value}),
		)
		frappe.db = types.SimpleNamespace(rollback=self._rollback)
		monkeypatch.setitem(sys.modules, "frappe", frappe)
		for name in (*_MODULES, _SCHEMA):
			monkeypatch.delitem(sys.modules, name, raising=False)
		self.poller = importlib.import_module(_MODULES[0])
		self.set(
			is_ready=lambda: True,
			read_site=site,
			FrappeItemPort=lambda: self.port,
			utc_now=lambda: self.now,
			_sleep=self.pauses.append,
			capture_tick_error=lambda exc, **_kw: self.captured.append(exc),
		)

	def _rollback(self):
		self.rollbacks += 1

	def set(self, **names):
		for name, value in names.items():
			self._monkeypatch.setattr(self.poller, name, value)

	def tick(self, *answers, wanted=None):
		client = _Client(answers, wanted or request())
		self.set(_build_client=lambda _rid: client)
		self.poller.run_item_setup_poll()
		return client.sent


@pytest.fixture
def bench(monkeypatch):
	yield _Bench(monkeypatch)
	for name in (*_MODULES, _SCHEMA):
		sys.modules.pop(name, None)


def test_a_wanted_item_is_created_and_reported(bench):
	(body,) = bench.tick(("recorded",))
	assert (body["outcome"], body["observedAt"]) == ("completed", "2026-12-25T10:01:00.000Z")
	assert [(line["productRef"], line["createdNow"]) for line in body["lines"]] == [(PRODUCT, True)]
	assert bench.rollbacks == 1 and bench.log.events == [("info", "item_setup.report.recorded")]


def test_a_lost_answer_is_repeated_without_a_second_item(bench):
	def lost(_ref, _body):
		raise ConnectionError("no answer")

	client = _Client([], request())
	client.report = lost
	bench.set(_build_client=lambda _rid: client)
	with pytest.raises(ConnectionError):
		bench.poller.run_item_setup_poll()
	(body,) = bench.tick(("recorded",))
	assert body["lines"][0]["createdNow"] is False and len(bench.port.created) == 1


def test_nothing_wanted_touches_nothing(bench):
	client = _Client([], None)
	bench.set(_build_client=lambda _rid: client)
	bench.poller.run_item_setup_poll()
	assert (client.sent, bench.port.looks, bench.log.events) == ([], 0, [])


def test_an_expired_request_is_dropped(bench):
	bench.now = _NOW + timedelta(minutes=9)
	assert bench.tick() == [] and bench.port.looks == 0


def test_a_site_without_the_unique_field_is_not_ready_and_nothing_is_searched(bench):
	bench.set(is_ready=lambda: False)
	assert bench.tick(("recorded",)) == [{**FAILED, "failureCode": "not_ready"}]
	assert bench.port.looks == 0


def test_settings_that_cannot_be_read_are_a_failed_read(bench):
	def broken():
		raise ValueError("UOM map row is incomplete")

	bench.set(read_site=broken)
	assert bench.tick(("recorded",)) == [{**FAILED, "failureCode": "read_failed"}]
	assert len(bench.captured) == 1 and bench.port.looks == 0


def test_no_line_starts_past_the_time_budget(bench):
	clock = iter([0, 120, 121])
	bench.set(_clock=lambda: next(clock, 121))
	(body,) = bench.tick(("recorded",))
	assert body["lines"] == [{"productRef": PRODUCT, "result": "not_reached"}] and bench.port.looks == 0


@pytest.mark.parametrize("name, alerts", [("ErpnextBusy", 0), ("ValueError", 1)])
def test_a_busy_erpnext_is_no_alert_and_a_surprise_is(bench, name, alerts):
	error = {"ErpnextBusy": bench.poller.ErpnextBusy, "ValueError": ValueError}[name]

	def fail(_line):
		raise error("x")

	bench.port.on_create = fail
	(body,) = bench.tick(("recorded",))
	assert body["lines"][0]["result"] == "not_reached" and len(bench.captured) == alerts


def test_a_refused_report_closes_the_request_with_a_failure(bench):
	first, second = bench.tick(("invalid", "validation_error"), ("recorded",))
	assert first["outcome"] == "completed" and second == {**FAILED, "failureCode": "read_failed"}


def test_a_request_closed_by_backend_core_is_never_worked_on_again(bench):
	assert len(bench.tick(("settled", "request_already_settled"))) == 1
	assert bench.tick() == []
	assert len(bench.tick(("recorded",), wanted=request(requestRef=OTHER))) == 1
	assert REF in bench.settled.values()


def test_a_busy_backend_core_gets_the_same_body_again_a_few_times(bench):
	first, second = bench.tick(("busy", "", 60), ("recorded",))
	assert first == second and bench.pauses == [30]
	assert len(bench.tick(*[("busy", "", 1)] * 4)) == 4
	assert bench.log.events[-1] == ("error", "item_setup.report.not_recorded")


def test_a_missing_configuration_skips_the_tick(bench):
	def unset(_rid):
		raise ValueError("dp2_base_url and dp2_token are required")

	bench.set(_build_client=unset)
	bench.poller.run_item_setup_poll()
	assert bench.log.events == [("warning", "item_setup.poll.skipped")]


def test_the_job_time_limit_ends_the_tick_without_a_report(bench):
	class QueueTimeout(Exception):
		pass

	def on_alarm(_signum, _frame):
		raise QueueTimeout("the job's time is up")

	bench.port.on_create = lambda _line: signal.raise_signal(signal.SIGALRM)
	client = _Client([], request())
	bench.set(_build_client=lambda _rid: client)
	before = signal.signal(signal.SIGALRM, on_alarm)
	try:
		with pytest.raises(QueueTimeout):
			bench.poller.run_item_setup_poll()
	finally:
		signal.signal(signal.SIGALRM, before)
	assert client.sent == []


def test_no_report_is_repeated_past_the_end_of_the_request(bench):
	bench.now = request().expires_at - timedelta(seconds=1)
	assert len(bench.tick(("busy", "", 2))) == 1 and bench.pauses == []


def test_a_missing_product_reference_never_stops_an_install_or_a_migrate(bench, monkeypatch):
	schema = importlib.import_module(_SCHEMA)

	def refused(*_args):
		raise schema.G5IndexError("no index")

	monkeypatch.setattr(schema, "_ensure", refused)
	schema.ensure_item_product_ref()
	assert bench.rollbacks == 1 and bench.log.events == [("error", "item_setup.product_ref.not_ensured")]
