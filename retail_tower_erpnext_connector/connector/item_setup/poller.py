# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""Item setup poller (RTV-147): the scheduled entrypoint, every minute.

One tick asks Backend-Core for the tenant's one open request; most ticks end there, and a tenant that switched nothing
on never has one. With a request it works through the lines and sends one report. It is its own job, so it never holds
back posting.

Nothing is kept between ticks except the ref of a request that Backend-Core has closed to the Connector (409 or 404).
A tick that ends without a report is simply run again: an Item it had already created is found by its product
reference and reported as such.
"""

from __future__ import annotations

import time
from datetime import timedelta

import frappe

from ..job_time_limit import end_job_at_time_limit, silent_after_time_limit
from ..observability.sentry_client import capture_tick_error, report_unhandled
from ..request_id import new_request_id
from ..text import scrub
from . import contracts as c
from .flow import ErpnextBusy, run_lines
from .frappe_glue import LOGGER, FrappeItemPort, is_ready, read_site, utc_now
from .transport import BUSY, INVALID, RECORDED, SETTLED, ItemSetupClient, ReportResult

_JOB = "item_setup_poll"
_SETTLED_KEY = "rt_item_setup_settled"
_SETTLED_TTL_S = 24 * 3600
# No line starts past the first limit and no repeat of a report past the second, so the job, with a last line that waits
# for a lock (50 s) and two last calls of 35 s, stays under the 300 s of Frappe's default queue.
_LINES_BUDGET_S = 120
_TICK_BUDGET_S = 160
_MAX_SENDS = 4
_MAX_PAUSE_S = 30
_sleep = time.sleep
_clock = time.monotonic


def run_item_setup_poll() -> None:
	"""Scheduler entrypoint: pull, work through the lines, report."""
	request_id = new_request_id()
	with report_unhandled(job_name=_JOB, request_id=request_id), end_job_at_time_limit():
		_run_tick(request_id)


def _run_tick(request_id: str) -> None:
	log = frappe.logger(LOGGER)
	started = _clock()
	try:
		client = _build_client(request_id)
	except Exception as exc:  # config/auth not ready: skip the tick
		log.warning({"event": "item_setup.poll.skipped", "reason": scrub(str(exc))})
		return
	request = client.pull_request()
	if request is None or frappe.cache().get_value(_SETTLED_KEY) == request.request_ref:
		return
	if utc_now() >= request.expires_at:
		log.warning({"event": "item_setup.request.expired", "request_ref": request.request_ref})
		return
	report = _work(request, request_id, started + _LINES_BUDGET_S)
	result = _send(client, request, report, started + _TICK_BUDGET_S)
	if result.outcome == INVALID:
		# Nothing was recorded. Close the request in the contract's words; what was created is found by the next look.
		log.error(
			{
				"event": "item_setup.report.refused",
				"request_ref": request.request_ref,
				"code": scrub(result.code),
			}
		)
		result = _send(client, request, _failed(c.READ_FAILED), started + _TICK_BUDGET_S)
	_close(request, report, result)


def _work(request: c.ItemSetupRequest, request_id: str, deadline: float) -> dict:
	"""The report of one request. The read transaction is closed before it is sent."""

	def broken(line: c.Line, exc: Exception) -> None:
		_log_error("item_setup.line.broken", exc, request, request_id, product_ref=line.product_ref)

	try:
		if not is_ready():
			frappe.logger(LOGGER).error({"event": "item_setup.not_ready", "request_ref": request.request_ref})
			return _failed(c.NOT_READY)
		site = read_site()
	except Exception as exc:
		_log_error("item_setup.read.failed", exc, request, request_id)
		return _failed(c.READ_FAILED)
	try:
		lines = run_lines(
			FrappeItemPort(),
			request,
			site,
			time_is_up=lambda: utc_now() >= request.expires_at or _clock() >= deadline,
			broken=broken,
		)
	finally:
		frappe.db.rollback()
	return c.completed_report(lines, _iso(utc_now()))


def _log_error(event: str, exc: Exception, request: c.ItemSetupRequest, request_id: str, **extra) -> None:
	record = {"event": event, "request_ref": request.request_ref, **extra, "detail": scrub(str(exc), 500)}
	if isinstance(exc, ErpnextBusy):  # expected now and then; the product is asked about again
		frappe.logger(LOGGER).warning(record)
		return
	frappe.logger(LOGGER).error(record)
	capture_tick_error(exc, request_id=request_id, job_name=_JOB)


def _send(client: ItemSetupClient, request: c.ItemSetupRequest, body: dict, deadline: float) -> ReportResult:
	"""Send one body, again after a pause while Backend-Core is busy, not past the request's end or the budget."""
	result = client.report(request.request_ref, body)
	for _ in range(_MAX_SENDS - 1):
		pause = min(result.retry_after_s, _MAX_PAUSE_S)
		too_late = utc_now() + timedelta(seconds=pause) >= request.expires_at or _clock() + pause >= deadline
		if result.outcome != BUSY or too_late:
			break
		_sleep(pause)
		result = client.report(request.request_ref, body)
	return result


def _close(request: c.ItemSetupRequest, report: dict, result: ReportResult) -> None:
	lines = report.get("lines", [])
	record = {
		"request_ref": request.request_ref,
		"kind": request.kind,
		"lines": len(lines),
		"created": sum(1 for line in lines if line.get("createdNow")),
		"code": scrub(result.code),
	}
	log = frappe.logger(LOGGER)
	if result.outcome == RECORDED:
		log.info({"event": "item_setup.report.recorded", **record})
	elif result.outcome == SETTLED:
		# An earlier report holds the key, or the request is gone: never work on this one again.
		frappe.cache().set_value(_SETTLED_KEY, request.request_ref, expires_in_sec=_SETTLED_TTL_S)
		log.warning({"event": "item_setup.report.settled", **record})
	else:
		log.error({"event": "item_setup.report.not_recorded", "outcome": result.outcome, **record})


def _failed(code: str) -> dict:
	return c.failed_report(code, _iso(utc_now()))


def _iso(moment) -> str:
	return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _build_client(correlation_id: str) -> ItemSetupClient:
	from .. import auth_circuit_store  # the shared auth-backed transport, behind the RT-1429 auth circuit

	settings = frappe.get_doc("Connector Settings")
	transport = silent_after_time_limit(
		auth_circuit_store.guarded_transport(
			settings, job_name=_JOB, request_id=correlation_id, may_probe=False
		)
	)
	return ItemSetupClient(transport, correlation_id=correlation_id)
