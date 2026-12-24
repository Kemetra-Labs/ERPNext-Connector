# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-138 — the job queue's time limit is never an answer about an item (no frappe, no bench).

The bench proof on a real ERPNext is ``test_job_time_limit_db.py``. Here RQ is a real ``SIGALRM`` handler that raises
an ordinary exception once, as RQ's own does, and the posting legs are the real ones over their tests' ERP fakes.
"""

from __future__ import annotations

import signal
import sys
import threading

import pytest

from retail_tower_erpnext_connector.connector.job_time_limit import (
	JobTimeLimit,
	end_job_at_time_limit,
	silent_after_time_limit,
)
from retail_tower_erpnext_connector.connector.posting import transport as t
from retail_tower_erpnext_connector.connector.tick_summary import TickSummary

from .posting import test_lost_ack as legs
from .test_posting_poll_budget import poller_env  # noqa: F401 — the poller over a fake frappe

pytestmark = pytest.mark.skipif(not hasattr(signal, "SIGALRM"), reason="the job queue runs on POSIX only")


class QueueTimeout(Exception):
	"""RQ's ``JobTimeoutException``: an ordinary ``Exception``."""


@pytest.fixture
def queue():
	"""The queue's own handler, installed as RQ installs it before it runs a job."""

	def handler(_signum, _frame):
		raise QueueTimeout("Task exceeded maximum timeout value (300 seconds)")

	before = signal.signal(signal.SIGALRM, handler)
	yield handler
	signal.signal(signal.SIGALRM, before)


def _time_is_up():
	signal.raise_signal(signal.SIGALRM)


class _Transport:
	def __init__(self):
		self.calls = []

	def get(self, path, *, params, headers):
		self.calls.append(("get", path, params, headers))
		return {"items": []}

	def post(self, path, *, json, headers):
		self.calls.append(("post", path, json, headers))
		return "sent"


class TestTheLimitEndsTheJob:
	def test_no_exception_handler_on_the_way_can_take_it_for_its_own_error(self, queue):
		seen = []
		with pytest.raises(QueueTimeout) as raised, end_job_at_time_limit():
			try:
				_time_is_up()
			except Exception as exc:  # what a posting leg, a port or ERPNext does
				seen.append(exc)
			seen.append("went on")
		assert seen == []
		assert isinstance(raised.value.__cause__, JobTimeLimit)  # its traceback shows where the job was

	def test_a_half_made_document_is_still_undone(self, queue):
		undone = []
		with pytest.raises(QueueTimeout), end_job_at_time_limit():
			try:
				_time_is_up()
			except BaseException:  # the ports and the sale leg roll back to their savepoint like this
				undone.append(True)
				raise
		assert undone == [True]

	def test_the_queues_own_handler_is_back_afterwards(self, queue):
		with end_job_at_time_limit():
			assert signal.getsignal(signal.SIGALRM) is not queue
		assert signal.getsignal(signal.SIGALRM) is queue
		with pytest.raises(QueueTimeout), end_job_at_time_limit():
			_time_is_up()
		assert signal.getsignal(signal.SIGALRM) is queue

	def test_other_errors_pass_unchanged(self, queue):
		error = ValueError("a real error")
		with pytest.raises(ValueError) as raised, end_job_at_time_limit():
			raise error
		assert raised.value is error and raised.value.__cause__ is None

	@pytest.mark.parametrize("handler", [signal.SIG_DFL, signal.SIG_IGN])
	def test_without_a_time_limit_nothing_is_installed(self, handler):
		before = signal.signal(signal.SIGALRM, handler)
		try:
			with end_job_at_time_limit():
				assert signal.getsignal(signal.SIGALRM) == handler
		finally:
			signal.signal(signal.SIGALRM, before)

	def test_outside_the_main_thread_nothing_is_installed(self, queue):
		seen = []

		def job():
			with end_job_at_time_limit():
				seen.append(signal.getsignal(signal.SIGALRM))

		thread = threading.Thread(target=job)
		thread.start()
		thread.join()
		assert seen == [queue]


class TestNothingIsSentAfterTheLimit:
	def test_calls_pass_through_before_it(self, queue):
		transport = _Transport()
		with end_job_at_time_limit():
			silent = silent_after_time_limit(transport)
			assert silent.get("/a", params={"limit": 1}, headers={"h": "1"}) == {"items": []}
			assert silent.post("/b", json={"x": 1}, headers={}) == "sent"
		assert transport.calls == [("get", "/a", {"limit": 1}, {"h": "1"}), ("post", "/b", {"x": 1}, {})]

	def test_an_undo_that_fails_hides_the_limit_but_no_answer_leaves(self, queue):
		transport = _Transport()
		with pytest.raises(QueueTimeout), end_job_at_time_limit():
			silent = silent_after_time_limit(transport)
			try:
				try:
					_time_is_up()
				except BaseException:
					raise ConnectionError("the undo failed")  # as a failed rollback does
			except Exception:
				silent.post("/ack", json={"outcome": "permanently_rejected"}, headers={})
		assert transport.calls == []

	def test_a_limit_python_drops_in_a_finaliser_still_stops_the_job(self, queue, monkeypatch):
		dropped = []
		monkeypatch.setattr(sys, "unraisablehook", lambda info: dropped.append(info.exc_type))

		class Finalised:
			def __del__(self):
				_time_is_up()

		transport = _Transport()
		with pytest.raises(QueueTimeout), end_job_at_time_limit():
			silent = silent_after_time_limit(transport)
			Finalised()
			silent.get("/next-page", params={}, headers={})
		assert dropped == [JobTimeLimit] and transport.calls == []

	def test_the_next_job_starts_clean(self, queue):
		transport = _Transport()
		with pytest.raises(QueueTimeout), end_job_at_time_limit():
			_time_is_up()
		silent = silent_after_time_limit(transport)
		assert silent.post("/a", json={}, headers={}) == "sent"  # nothing is left behind in the process
		with end_job_at_time_limit():
			assert silent.post("/b", json={}, headers={}) == "sent"


class _HitAt:
	"""An ERP port on which the limit hits just before its n-th call (``None``: never, the calls are counted)."""

	def __init__(self, port, at=None):
		self._port, self._at, self.calls = port, at, 0

	def __getattr__(self, name):
		value = getattr(self._port, name)
		if not callable(value):
			return value

		def call(*args, **kwargs):
			self.calls += 1
			if self.calls == self._at:
				_time_is_up()
			return value(*args, **kwargs)

		return call


@pytest.mark.parametrize("kind", legs._KINDS)
def test_wherever_it_hits_a_leg_nothing_is_said_and_the_next_offer_posts_once(queue, kind):
	"""The sale legs need frappe (the bench test covers them); these nine have the same catch-all handlers."""
	post, make_port, make_item, documents = legs._KINDS[kind]
	counted = _HitAt(make_port())
	post(make_item(), t.PostingFeedClient(legs._BackendCore(), correlation_id="r"), counted)
	assert counted.calls > 3
	for at in range(1, counted.calls + 1):
		core, port = legs._BackendCore(), make_port()
		client = t.PostingFeedClient(silent_after_time_limit(core), correlation_id="r")
		with pytest.raises(QueueTimeout), end_job_at_time_limit():
			post(make_item(), client, _HitAt(port, at))
		assert core.sent == [], f"call {at} of {counted.calls}"
		legs._run_until_settled(kind, core, port)
		assert core.state == "posted" and len(port.submitted) == documents, f"call {at} of {counted.calls}"


class TestThePostingPoll:
	def _run(self, env, monkeypatch, process_page):
		monkeypatch.setattr(env.poller.worker, "process_page", process_page)
		monkeypatch.setattr(env.poller, "_keep_poll_logged", lambda: None)
		env.poller.run_posting_poll()

	def test_the_limit_leaves_the_poll_as_the_queues_exception_and_the_page_is_pulled_again(
		self,
		queue,
		poller_env,  # noqa: F811
		monkeypatch,
	):
		env = poller_env(enqueued_at=0.0, start=0.0, page_seconds=1.0, pages_available=1)

		def process_page(*_args, **_kwargs):
			try:
				_time_is_up()
			except Exception:
				pytest.fail("a handler took the limit for its own error")

		with pytest.raises(QueueTimeout):
			self._run(env, monkeypatch, process_page)
		assert env.saved_cursors == []
		(line,) = [r for _, r in env.log.records if r.get("event") == "posting.poll.capacity"]
		assert line["stopped_by"] == "time_limit"


def test_the_tick_summary_names_the_limit():
	summary = TickSummary("x.capacity", "rid")
	with pytest.raises(JobTimeLimit), summary.exit_reason():
		raise JobTimeLimit("300 seconds")
	assert summary.stopped_by == "time_limit"
