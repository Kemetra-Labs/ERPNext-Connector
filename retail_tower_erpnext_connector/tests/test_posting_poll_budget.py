# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1383 — the posting poll must end before the next scheduler tick.

RT-1354 fixed the every-other-minute phase skip. What is left (RT-317 run a1c4, lab-03, 2026-11-13): the
poll was enqueued on time at the :37 tick but started 13 s later behind ~11 hourly jobs, then ran 57 s
(a drain of the backlog). The next tick, at :36, found the job still running and Frappe refused to
enqueue it (single-flight), so nothing posted for 51 s after the run ended (17:01:46.7 to 17:02:37.9).

The poll loop had no time bound, only ``_MAX_PAGES_PER_TICK``. The fix: do not start another page when it
could not finish before the next tick (measured from the RQ enqueue time, with a margin). The poll then
ends before the tick, Frappe enqueues the next one on time, and nothing runs twice.

Frappe-free: the budget is a pure helper, and the loop is driven over a fake clock and a fake page.
"""

import importlib
import sys
import types
from datetime import UTC, timedelta, timezone
from itertools import pairwise

import pytest

from retail_tower_erpnext_connector.connector.posting.tick_budget import TickBudget
from retail_tower_erpnext_connector.connector.posting.waiting_items import WaitingItems

_POLLER = "retail_tower_erpnext_connector.connector.posting.poller"
_PKG = "retail_tower_erpnext_connector.connector.posting"
_SCHEMA = "retail_tower_erpnext_connector.connector.schema"
_GUARD = f"{_PKG}.index_guard"
_SCHEDULING = "retail_tower_erpnext_connector.connector.scheduling"
_MISSING = object()


class TestTickBudget:
	def test_deadline_is_the_enqueue_time_plus_the_interval_minus_the_margin(self):
		b = TickBudget(enqueued_at=1000.0, started_at=1013.0, interval=60.0, margin=5.0)
		assert b.deadline == 1055.0

	def test_the_interval_is_pinned_to_the_cron_it_is_measured_against(self):
		# The deadline assumes one tick per minute; a hooks.py cron change must change this too.
		from retail_tower_erpnext_connector import hooks
		from retail_tower_erpnext_connector.connector.posting.tick_budget import TICK_INTERVAL_SECONDS

		poll = "retail_tower_erpnext_connector.connector.posting.poller.run_posting_poll"
		assert hooks.scheduler_events["cron"]["* * * * *"][0] == poll
		assert TICK_INTERVAL_SECONDS == 60.0

	def test_another_page_is_allowed_only_if_it_is_expected_to_finish_before_the_deadline(self):
		b = TickBudget(enqueued_at=0.0, started_at=13.0)  # deadline 55
		assert b.allows_another_page(now=35.0, last_page_seconds=20.0) is True  # 35 + 20 = 55
		assert b.allows_another_page(now=35.0, last_page_seconds=20.1) is False

	def test_a_missing_enqueue_time_falls_back_to_the_start_time(self):
		b = TickBudget(enqueued_at=None, started_at=100.0)
		assert b.deadline == 155.0

	@pytest.mark.parametrize("enqueued_at", [-10_000.0, 5000.0, float("nan")])
	def test_an_unusable_enqueue_time_falls_back_to_the_start_time(self, enqueued_at):
		# Clock skew or a stale RQ value must neither stop every poll after one page nor lift the bound.
		b = TickBudget(enqueued_at=enqueued_at, started_at=100.0)
		assert b.deadline == 155.0

	def test_a_queue_wait_longer_than_the_interval_still_runs_one_page(self):
		b = TickBudget(enqueued_at=0.0, started_at=70.0)  # waited 70 s in the queue
		assert b.allows_another_page(now=71.0, last_page_seconds=1.0) is False  # but the caller ran page 1


class _Clock:
	def __init__(self, now):
		self.now = now

	def __call__(self):
		return self.now


class _Logger:
	def __init__(self):
		self.records = []

	def info(self, record):
		self.records.append(("info", record))

	def warning(self, record):
		self.records.append(("warning", record))

	def error(self, record):
		self.records.append(("error", record))


@pytest.fixture
def poller_env(monkeypatch):
	"""The poller over a fake ``frappe`` with a fake clock, cursor store and ``process_page``."""
	pkg = importlib.import_module(_PKG)
	# `connector.scheduling` is imported by the poller and binds the fake frappe: restore it too, or a
	# later test (the bench DB tests) would get a module bound to this file's fake.
	names = ("frappe", _POLLER, f"{_PKG}.frappe_store", f"{_PKG}.frappe_glue", _SCHEDULING)
	saved = [(sys.modules, n, sys.modules.get(n, _MISSING)) for n in names]
	saved += [(vars(pkg), n, vars(pkg).get(n, _MISSING)) for n in ("poller", "frappe_store", "frappe_glue")]
	saved_stubs = {n: sys.modules.get(n, _MISSING) for n in (_SCHEMA, _GUARD)}

	def _load(*, enqueued_at, start, page_seconds, pages_available):
		fake = types.ModuleType("frappe")
		fake._logger = _Logger()
		fake.logger = lambda name=None: fake._logger
		fake.exceptions = types.SimpleNamespace()  # the glue resolves its duplicate-key classes lazily
		sys.modules["frappe"] = fake
		for name in names[1:]:
			sys.modules.pop(name, None)
		poller = importlib.import_module(_POLLER)
		clock = _Clock(start)
		env = types.SimpleNamespace(poller=poller, clock=clock, log=fake._logger, saved_cursors=[], pulls=[])

		def process_page(client, ack_client, *, since, post_valid):
			env.pulls.append(since)
			clock.now += page_seconds
			n = len(env.pulls)
			more = n < pages_available
			return types.SimpleNamespace(
				cursor=f"c{n}",
				next_page_token="t" if more else None,
				degraded=False,
				degraded_message=None,
				posted_count=0,
				rejected_refs=(),
				ack_failed_refs=(),
			)

		monkeypatch.setattr(poller.worker, "process_page", process_page)  # worker is shared: restored
		poller._now = clock
		poller._monotonic = clock  # one fake clock drives both; a wall-clock step is tested separately
		env.real_job_enqueued_at = poller._job_enqueued_at
		poller._job_enqueued_at = lambda: enqueued_at
		env.real_ready_posting_path = poller._ready_posting_path
		poller._ready_posting_path = lambda rid, summary: (types.SimpleNamespace(), lambda item: None)
		poller._load_cursor = lambda: None
		poller._save_cursor = env.saved_cursors.append
		poller._load_waiting = lambda time_limited: WaitingItems(  # RTV-140: nothing waits (its own tests)
			None, save=lambda entries: None, now=clock, time_limited=time_limited
		)
		poller._set_mark = lambda mark: None
		# The tick's G5 guard (its own tests cover it) is stubbed green: this file is about the loop.
		sys.modules[_SCHEMA] = types.SimpleNamespace(index_present=lambda *a, **k: True)
		sys.modules[_GUARD] = types.SimpleNamespace(evaluate=lambda f: types.SimpleNamespace(ok=True))
		return env

	yield _load
	for stub in (_SCHEMA, _GUARD):
		sys.modules.pop(stub, None)
		if saved_stubs[stub] is not _MISSING:
			sys.modules[stub] = saved_stubs[stub]
	for namespace, name, value in saved:
		namespace.pop(name, None)
		if value is not _MISSING:
			namespace[name] = value


class TestJobEnqueuedAt:
	"""The real ``_job_enqueued_at`` over a fake ``rq`` (the parts most likely to break on an RQ upgrade)."""

	@pytest.fixture
	def enqueued_at(self, poller_env, monkeypatch):
		env = poller_env(enqueued_at=None, start=0.0, page_seconds=1.0, pages_available=1)

		def _with_rq(job):
			rq = types.ModuleType("rq")
			if isinstance(job, Exception):

				def _raise():
					raise job

				rq.get_current_job = _raise
			else:
				rq.get_current_job = lambda: job
			monkeypatch.setitem(sys.modules, "rq", rq)
			return env.real_job_enqueued_at()

		return _with_rq

	def test_naive_utc_enqueued_at_becomes_epoch_seconds(self, enqueued_at):
		from datetime import datetime

		job = types.SimpleNamespace(enqueued_at=datetime(2026, 11, 13, 15, 0, 37))  # RQ stores naive UTC
		assert enqueued_at(job) == datetime(2026, 11, 13, 15, 0, 37, tzinfo=UTC).timestamp()

	def test_an_aware_enqueued_at_is_not_shifted(self, enqueued_at):
		from datetime import datetime

		moment = datetime(2026, 11, 13, 17, 0, 37, tzinfo=timezone(timedelta(hours=2)))
		assert enqueued_at(types.SimpleNamespace(enqueued_at=moment)) == moment.timestamp()

	@pytest.mark.parametrize("job", [None, types.SimpleNamespace(enqueued_at=None), RuntimeError("no rq")])
	def test_no_job_or_a_failure_gives_none_and_never_raises(self, enqueued_at, job):
		assert enqueued_at(job) is None


class TestPollerLoop:
	def test_a1c4_the_poll_stops_before_the_next_tick(self, poller_env):
		# a1c4: enqueued at 0, started at 13 (queue wait), pages of ~22 s, a deep backlog (many pages).
		env = poller_env(enqueued_at=0.0, start=13.0, page_seconds=22.0, pages_available=20)
		env.poller._run_posting_tick("rid")
		# page 1 ends at 35; another 22 s page would end at 57 > 55 -> stop. Before the fix: all 20 pages.
		assert len(env.pulls) == 1
		assert env.clock.now == 35.0
		assert env.clock.now < 60.0  # ends before the next tick, so Frappe can enqueue the next poll

	def test_the_cursor_is_saved_after_each_page_and_resumes_where_the_stop_left_it(self, poller_env):
		env = poller_env(enqueued_at=0.0, start=0.0, page_seconds=20.0, pages_available=20)
		env.poller._run_posting_tick("rid")
		# 0 -> 20 -> 40, a third page would end at 60 > 55: two pages, both cursors saved, none re-pulled.
		assert env.pulls == [None, "c1"]
		assert env.saved_cursors == ["c1", "c2"]

	def test_the_first_page_always_runs_even_when_the_queue_wait_used_the_whole_budget(self, poller_env):
		env = poller_env(enqueued_at=0.0, start=80.0, page_seconds=5.0, pages_available=20)
		env.poller._run_posting_tick("rid")
		assert env.pulls == [None]
		assert env.saved_cursors == ["c1"]

	def test_a_short_backlog_is_unchanged_it_drains_and_stops_on_the_empty_token(self, poller_env):
		env = poller_env(enqueued_at=0.0, start=1.0, page_seconds=3.0, pages_available=3)
		env.poller._run_posting_tick("rid")
		assert len(env.pulls) == 3
		assert not [r for _, r in env.log.records if r.get("event") == "posting.poll.budget_stop"]

	def test_a_budget_stop_is_logged_once_with_its_numbers(self, poller_env):
		env = poller_env(enqueued_at=0.0, start=13.0, page_seconds=22.0, pages_available=20)
		env.poller._run_posting_tick("rid")
		stops = [r for _, r in env.log.records if r.get("event") == "posting.poll.budget_stop"]
		assert len(stops) == 1
		assert stops[0]["pages"] == 1

	def test_a_wall_clock_step_back_does_not_shorten_the_measured_page(self, poller_env):
		# The page duration comes from the monotonic clock: an NTP step back of 30 s during a 40 s page
		# must not make it look like 10 s (which would let a second page start and overrun the tick).
		env = poller_env(enqueued_at=0.0, start=13.0, page_seconds=0.0, pages_available=20)
		wall, mono = _Clock(13.0), _Clock(0.0)
		env.poller._now, env.poller._monotonic = wall, mono

		def process_page(client, ack_client, *, since, post_valid):
			env.pulls.append(since)
			mono.now += 40.0
			wall.now += 40.0 - 30.0  # the wall clock was stepped back 30 s meanwhile
			return types.SimpleNamespace(
				posted_count=0,
				rejected_refs=(),
				ack_failed_refs=(),
				cursor="c",
				next_page_token="t",
				degraded=False,
				degraded_message=None,
			)

		env.poller.worker.process_page = (
			process_page  # restored by the fixture's monkeypatch of the attribute
		)
		env.poller._run_posting_tick("rid")
		assert len(env.pulls) == 1  # 23 + 40 > 55: stop (a wall-clock duration of 10 s would have continued)

	def test_the_page_cap_still_applies(self, poller_env):
		env = poller_env(enqueued_at=0.0, start=0.0, page_seconds=0.01, pages_available=1000)
		env.poller._run_posting_tick("rid")
		assert len(env.pulls) == env.poller._MAX_PAGES_PER_TICK


def _simulate(*, queue_wait, backlog_seconds, page_seconds, budgeted, ticks=10):
	"""The scheduler single-flight model with the poll's own stop rule. Returns [(start, end), ...].

	A tick every 60 s (at :37 of each minute). The poll starts ``queue_wait`` s after its tick and, per
	page, takes ``page_seconds`` while ``backlog_seconds`` of work remains (the first run has a backlog,
	later runs a steady ~one page). Without the budget the run drains everything.
	"""
	runs = []
	running_until = None
	backlog = backlog_seconds
	for n in range(ticks):
		tick = 37.0 + 60.0 * n
		if running_until is not None and tick < running_until:
			continue  # "Skipped queueing ... found in queue"
		start = tick + queue_wait
		t, pages = start, 0
		while backlog > 0:
			t += page_seconds
			backlog -= page_seconds
			pages += 1
			if budgeted:
				b = TickBudget(enqueued_at=tick, started_at=start)
				if not b.allows_another_page(now=t, last_page_seconds=page_seconds):
					break
		runs.append((start, t))
		running_until = t
		backlog = max(backlog, 0) + page_seconds  # about one page of new sales arrives per minute
	return runs


class TestScheduleModel:
	def test_without_the_budget_the_a1c4_shape_loses_a_tick(self):
		runs = _simulate(queue_wait=13.0, backlog_seconds=57.0, page_seconds=19.0, budgeted=False)
		assert runs[0][1] > 97.0  # runs past the 97 s tick (37 + 60): that tick is skipped
		assert runs[1][0] - runs[0][0] > 60.0

	def test_with_the_budget_no_tick_is_lost_and_no_two_polls_overlap(self):
		runs = _simulate(queue_wait=13.0, backlog_seconds=57.0, page_seconds=19.0, budgeted=True)
		starts = [s for s, _ in runs]
		assert all(b - a == 60.0 for a, b in pairwise(starts)), runs
		assert all(nxt_start >= end for (_, end), (nxt_start, _) in pairwise(runs))


# --- RT-1771 (PERF-CN-01): one capacity line per tick, at a level the lab keeps -----------------------

_SECRET = "dp2_token=sk-live-9f8e7d Bearer eyJhbGciOi.secret-part"
_ALLOWED_TEXT = {"event", "request_id", "stopped_by"}


def _capacity(env):
	return [(level, r) for level, r in env.log.records if r.get("event") == "posting.poll.capacity"]


def _assert_clean(record):
	"""Numbers, None, the request id and closed-set words only: no free text can ride on the line."""
	for key, value in record.items():
		if key in _ALLOWED_TEXT:
			assert isinstance(value, str)
		else:
			assert value is None or (isinstance(value, int | float) and not isinstance(value, bool)), key


class TestCapacitySummary:
	def test_a_no_op_tick_emits_exactly_one_line_at_error(self, poller_env):
		env = poller_env(enqueued_at=7.0, start=10.0, page_seconds=0.5, pages_available=1)
		env.poller._run_posting_tick("rid-1")
		((level, rec),) = _capacity(env)
		assert level == "error"  # Frappe drops INFO and WARNING outside the dev server
		assert rec["stopped_by"] == "caught_up"
		assert rec["pages"] == 1 and rec["items"] == 0
		assert rec["queue_wait_s"] == 3.0 and rec["max_page_s"] == 0.5
		assert rec["request_id"] == "rid-1"
		_assert_clean(rec)

	def test_the_budget_stop_is_a_distinct_event_the_lab_keeps_and_the_summary_says_why(self, poller_env):
		env = poller_env(enqueued_at=0.0, start=13.0, page_seconds=22.0, pages_available=20)
		env.poller._run_posting_tick("rid")
		stops = [(lvl, r) for lvl, r in env.log.records if r.get("event") == "posting.poll.budget_stop"]
		assert [lvl for lvl, _ in stops] == ["error"]
		((_, rec),) = _capacity(env)
		assert rec["stopped_by"] == "budget" and rec["pages"] == 1 and rec["max_page_s"] == 22.0

	def test_the_page_cap_is_its_own_stop_reason(self, poller_env):
		env = poller_env(enqueued_at=0.0, start=0.0, page_seconds=0.01, pages_available=1000)
		env.poller._run_posting_tick("rid")
		((_, rec),) = _capacity(env)
		assert rec["stopped_by"] == "page_cap" and rec["pages"] == env.poller._MAX_PAGES_PER_TICK

	def test_outcomes_are_counted_per_kind(self, poller_env):
		env = poller_env(enqueued_at=None, start=0.0, page_seconds=1.0, pages_available=1)
		outcomes = iter(["posted", "posted", "failed_transient"])
		env.poller._ready_posting_path = lambda rid, summary: (
			types.SimpleNamespace(),
			lambda item: next(outcomes),
		)

		def process_page(client, ack_client, *, since, post_valid):
			for _ in range(3):
				post_valid(types.SimpleNamespace(work_item_ref="w", kind="sale_post", external_id="s"))
			return types.SimpleNamespace(
				cursor="c1",
				next_page_token=None,
				degraded=True,
				degraded_message="x",
				posted_count=3,
				rejected_refs=("bad-1",),
				ack_failed_refs=(),
			)

		env.poller.worker.process_page = process_page
		env.poller._run_posting_tick("rid")
		((_, rec),) = _capacity(env)
		assert rec["items"] == 4 and rec["queue_wait_s"] is None
		assert rec["outcome_posted"] == 2 and rec["outcome_failed_transient"] == 1
		assert rec["outcome_feed_invalid_rejected"] == 1 and rec["outcome_degraded_page"] == 1
		_assert_clean(rec)

	def test_a_missing_index_tick_still_emits_one_line(self, poller_env):
		env = poller_env(enqueued_at=0.0, start=0.0, page_seconds=1.0, pages_available=1)
		sys.modules[_GUARD] = types.SimpleNamespace(
			evaluate=lambda f: types.SimpleNamespace(ok=False, missing=("idx",), error="missing")
		)
		env.poller._run_posting_tick("rid")
		((_, rec),) = _capacity(env)
		assert rec["stopped_by"] == "guard_missing_index" and rec["pages"] == 0

	def test_a_skipped_tick_emits_one_line_that_carries_no_secret(self, poller_env):
		env = poller_env(enqueued_at=0.0, start=0.0, page_seconds=1.0, pages_available=1)
		env.poller._ready_posting_path = env.real_ready_posting_path

		def _boom(_rid):
			raise RuntimeError(_SECRET)

		env.poller._build_posting_path = _boom
		env.poller._run_posting_tick("rid")
		((_, rec),) = _capacity(env)
		assert rec["stopped_by"] == "skipped" and rec["pages"] == 0
		assert "sk-live" not in repr(rec) and "eyJ" not in repr(rec)
		_assert_clean(rec)

	def test_the_preflight_time_and_an_incompatible_site_are_reported(self, poller_env):
		env = poller_env(enqueued_at=0.0, start=0.0, page_seconds=1.0, pages_available=1)
		env.poller._ready_posting_path = env.real_ready_posting_path

		def _preflight():
			env.clock.now += 2.5
			return False

		env.poller._build_posting_path = lambda _rid: (types.SimpleNamespace(), lambda item: None, _preflight)
		env.poller._run_posting_tick("rid")
		((_, rec),) = _capacity(env)
		assert rec["stopped_by"] == "incompatible" and rec["preflight_s"] == 2.5

	def test_a_tick_that_raises_still_emits_one_line_and_re_raises(self, poller_env):
		env = poller_env(enqueued_at=0.0, start=0.0, page_seconds=1.0, pages_available=1)

		def process_page(*a, **k):
			raise RuntimeError(_SECRET)

		env.poller.worker.process_page = process_page
		with pytest.raises(RuntimeError):
			env.poller._run_posting_tick("rid")
		((_, rec),) = _capacity(env)
		assert rec["stopped_by"] == "error" and "sk-live" not in repr(rec)

	def test_a_failing_logger_never_hides_the_tick(self, poller_env):
		env = poller_env(enqueued_at=0.0, start=0.0, page_seconds=1.0, pages_available=1)

		def _broken(record):
			raise OSError("disk full")

		env.log.error = _broken
		env.poller._run_posting_tick("rid")  # does not raise
		assert env.saved_cursors == ["c1"]

	def test_an_open_auth_circuit_is_not_counted_as_an_error(self, poller_env):
		from retail_tower_erpnext_connector.connector.auth_circuit import AuthCircuitOpen

		env = poller_env(enqueued_at=0.0, start=0.0, page_seconds=1.0, pages_available=1)

		def process_page(*a, **k):
			raise AuthCircuitOpen(30)

		env.poller.worker.process_page = process_page
		with pytest.raises(AuthCircuitOpen):  # run_posting_poll's report_unhandled ends it quietly
			env.poller._run_posting_tick("rid")
		((_, rec),) = _capacity(env)
		assert rec["stopped_by"] == "auth_circuit_open" and rec["pages"] == 0
