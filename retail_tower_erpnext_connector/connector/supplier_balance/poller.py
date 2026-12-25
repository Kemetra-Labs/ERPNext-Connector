# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""Supplier balance poller (RTV-42): the scheduled entrypoint, every minute.

A person who opens a supplier's page may be waiting for this reading, so it has its own job, beside posting.
One tick asks Backend-Core for the tenant's one open request; most ticks end there. With a request it opens a
new ERPNext snapshot, reads everything, closes the snapshot and sends the report.

Nothing is kept between ticks except the ref of a request Backend-Core has closed to the Connector (409 or 404):
a tick that fails is simply run again, and the request expires in Backend-Core if none succeeds. A read that fails
is reported as ``read_failed``, so the person is told now and can ask again. Purchase posting does not have to be
on: a reading with no documents is valid.

When Backend-Core asks for the books (RTV-88) or the opening documents (RTV-90) too, they are read after the balances
and ride on the same report, failed ones included. They never cost a reading: what cannot be read is left out, and a report that Backend-Core
refuses with them (rolled back after it asked, or just over the size limit) is sent once more without them.
"""

from __future__ import annotations

import time
from dataclasses import replace

import frappe

from ..job_time_limit import end_job_at_time_limit, silent_after_time_limit
from ..observability.sentry_client import capture_tick_error, report_unhandled
from ..request_id import new_request_id
from ..text import scrub
from .contracts import READ_FAILED, RESULT_TOO_LARGE, FailedSupplierBalanceReport
from .frappe_glue import FrappeBalanceSource, TooManyOpeningDocuments, utc_now
from .reader import build_report
from .transport import BUSY, INVALID, RECORDED, SETTLED, TOO_LARGE, ReportResult, SupplierBalanceClient

_LOGGER = "retail_tower_supplier_balance"
_JOB = "supplier_balance_poll"
_SETTLED_KEY = "rt_supplier_balance_settled"
_SETTLED_TTL_S = 24 * 3600
# 425/503: the same body again after `Retry-After`, a few times. No repeat starts past the budget, so the job, with
# up to three last 35 s calls (this body, the one with the balances alone, a typed failure), stays under the 300 s of
# Frappe's default queue after a read of ordinary length. The read is not in the budget: past the 300 s the job ends
# without a report (RTV-138), and the next tick reads again.
_MAX_SENDS = 4
_MAX_PAUSE_S = 30
_TICK_BUDGET_S = 160
_STATEMENT_TIMEOUT = 1969  # MariaDB ER_STATEMENT_TIMEOUT
_sleep = time.sleep
_clock = time.monotonic


def run_supplier_balance_poll() -> None:
	"""Scheduler entrypoint: pull, read ERPNext once, report."""
	request_id = new_request_id()
	with report_unhandled(job_name=_JOB, request_id=request_id), end_job_at_time_limit():
		_run_tick(request_id)


def _run_tick(request_id: str) -> None:
	log = frappe.logger(_LOGGER)
	deadline = _clock() + _TICK_BUDGET_S
	try:
		client = _build_client(request_id)
	except Exception as exc:  # config/auth not ready: skip the tick
		log.warning({"event": "supplier_balance.poll.skipped", "reason": scrub(str(exc))})
		return
	request = client.pull_request()
	if request is None or frappe.cache().get_value(_SETTLED_KEY) == request.request_ref:
		return
	if utc_now() >= request.expires_at:
		log.warning({"event": "supplier_balance.request.expired", "request_ref": request.request_ref})
		return
	report = _read(request, request_id)
	result = _send(client, request, report.to_wire(), deadline)
	balances = replace(report, books=None, opening_documents=None)
	if result.outcome in (INVALID, TOO_LARGE) and report != balances:
		log.error(
			{
				"event": "supplier_balance.extra_parts.refused",
				"request_ref": request.request_ref,
				"code": scrub(result.code),
			}
		)
		result = _send(client, request, balances.to_wire(), deadline)
	if result.outcome in (INVALID, TOO_LARGE):
		# Nothing was recorded. Say so in the contract's words, so the person is not told "offline".
		log.error(
			{
				"event": "supplier_balance.report.refused",
				"request_ref": request.request_ref,
				"code": scrub(result.code),
			}
		)
		code = RESULT_TOO_LARGE if result.outcome == TOO_LARGE else READ_FAILED
		result = _send(client, request, _failed(code).to_wire(), deadline)
	_close(request.request_ref, result)


def _read(request, request_id: str):
	"""The report of one ERPNext snapshot; any failure to read is ``read_failed``."""
	source = FrappeBalanceSource()
	source.open_snapshot()
	try:
		try:
			report = build_report(source, request, read_at=_iso(utc_now()))
		except Exception as exc:
			_read_error("supplier_balance.read.failed", exc, request, request_id)
			report = _failed(READ_FAILED)
		wanted = request.opening_source_system
		return replace(
			report,
			books=_extra("books", lambda: source.books(request.include_books_checks), request, request_id)
			if request.include_books
			else None,
			opening_documents=_extra(
				"opening_documents", lambda: source.opening_documents(wanted), request, request_id
			)
			if wanted
			else None,
		)
	finally:
		source.close_snapshot()


def _extra(part: str, read, request, request_id: str):
	"""A part that was asked for beside the balances, or ``None`` when it could not be read: never a guess."""
	try:
		return read()
	except Exception as exc:
		event = f"supplier_balance.{part}.left_out"
		slow = isinstance(exc, TimeoutError) or exc.args[:1] == (_STATEMENT_TIMEOUT,)
		if slow or isinstance(exc, TooManyOpeningDocuments):
			# A very large site: expected, and every reading would alert.
			detail = "time limit" if slow else "too many"
			frappe.logger(_LOGGER).warning(
				{"event": event, "request_ref": request.request_ref, "detail": detail}
			)
		else:
			_read_error(event, exc, request, request_id)
		return None


def _read_error(event: str, exc: Exception, request, request_id: str) -> None:
	frappe.logger(_LOGGER).error(
		{"event": event, "request_ref": request.request_ref, "detail": scrub(str(exc))}
	)
	capture_tick_error(exc, request_id=request_id, job_name=_JOB)


def _send(client: SupplierBalanceClient, request, body: dict, deadline: float) -> ReportResult:
	"""Send one body, again after a pause while Backend-Core is busy, not past the request's end or the budget."""
	result = client.report(request.request_ref, body)
	for _ in range(_MAX_SENDS - 1):
		pause = min(result.retry_after_s, _MAX_PAUSE_S)
		if result.outcome != BUSY or utc_now() >= request.expires_at or _clock() + pause >= deadline:
			break
		_sleep(pause)
		result = client.report(request.request_ref, body)
	return result


def _close(ref: str, result: ReportResult) -> None:
	record = {"request_ref": ref, "code": scrub(result.code)}
	log = frappe.logger(_LOGGER)
	if result.outcome == RECORDED:
		log.info({"event": "supplier_balance.report.recorded", **record})
	elif result.outcome == SETTLED:
		# An earlier report holds the key, or the request is gone: never work on this one again.
		frappe.cache().set_value(_SETTLED_KEY, ref, expires_in_sec=_SETTLED_TTL_S)
		log.warning({"event": "supplier_balance.report.settled", **record})
	else:
		log.error({"event": "supplier_balance.report.not_recorded", "outcome": result.outcome, **record})


def _failed(code: str) -> FailedSupplierBalanceReport:
	return FailedSupplierBalanceReport(code, _iso(utc_now()))


def _iso(moment) -> str:
	return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _build_client(correlation_id: str) -> SupplierBalanceClient:
	from .. import auth_circuit_store  # the shared auth-backed transport, behind the RT-1429 auth circuit

	settings = frappe.get_doc("Connector Settings")
	transport = silent_after_time_limit(
		auth_circuit_store.guarded_transport(
			settings, job_name=_JOB, request_id=correlation_id, may_probe=False
		)
	)
	return SupplierBalanceClient(transport, correlation_id=correlation_id)
