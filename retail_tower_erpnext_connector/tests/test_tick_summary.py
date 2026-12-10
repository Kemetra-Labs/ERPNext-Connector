# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1771 (PERF-CN-01) — the tick capacity summary record holds no free text."""

import math

from retail_tower_erpnext_connector.connector.tick_summary import TickSummary, queue_wait_seconds, word


class _Logger:
	def __init__(self):
		self.records = []

	def error(self, record):
		self.records.append(record)


def test_words_are_closed_set_identifiers_and_anything_else_becomes_other():
	assert word("caught_up") == "caught_up"
	for bad in ("Bearer abc", "dp2_token=x", "x" * 41, "", None, 3, "Posted"):
		assert word(bad) == "other"


def test_the_record_drops_free_text_and_non_finite_numbers():
	clock = iter([0.0, 4.0])
	s = TickSummary("x.capacity", "rid", monotonic=lambda: next(clock))
	s.stop("token=sk-live-1")
	s.count("Bearer eyJ.secret")
	s.count("posted", 2)
	s.count("posted", 0)
	s.preflight_s = math.nan
	s.queue_wait_s = True  # a bool is not a duration
	s.page(1.234, items=3)
	logger = _Logger()
	s.emit(logger)
	(rec,) = logger.records
	assert rec == {
		"event": "x.capacity",
		"request_id": "rid",
		"stopped_by": "other",
		"queue_wait_s": None,
		"preflight_s": None,
		"pages": 1,
		"items": 3,
		"max_page_s": 1.23,
		"elapsed_s": 4.0,
		"outcome_other": 1,
		"outcome_posted": 2,
	}


def test_queue_wait_is_none_without_an_enqueue_time():
	assert queue_wait_seconds(None, 10.0) is None
	assert queue_wait_seconds(float("inf"), 10.0) is None
	assert queue_wait_seconds(7.04, 10.0) == 3.0


def test_exit_reason_names_auth_exits_apart_from_errors_and_re_raises():
	import pytest

	from retail_tower_erpnext_connector.connector.auth_circuit import AuthCircuitOpen, AuthRefused

	for exc, reason in (
		(AuthCircuitOpen(30), "auth_circuit_open"),
		(AuthRefused(401), "auth_refused"),
		(RuntimeError("x"), "error"),
	):
		s = TickSummary("x.capacity", "rid")
		with pytest.raises(type(exc)), s.exit_reason():
			raise exc
		assert s.stopped_by == reason
