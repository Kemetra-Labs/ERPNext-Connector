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
"""

from __future__ import annotations

import time

import frappe

from ..observability.sentry_client import capture_tick_error, report_unhandled
from ..request_id import new_request_id
from ..text import scrub
from .contracts import READ_FAILED, RESULT_TOO_LARGE, FailedSupplierBalanceReport
from .frappe_glue import FrappeBalanceSource, utc_now
from .reader import build_report
from .transport import BUSY, INVALID, RECORDED, SETTLED, TOO_LARGE, ReportResult, SupplierBalanceClient

_LOGGER = "retail_tower_supplier_balance"
_JOB = "supplier_balance_poll"
_SETTLED_KEY = "rt_supplier_balance_settled"
_SETTLED_TTL_S = 24 * 3600
# 425/503: the same body again after `Retry-After`, a few times. No repeat starts past the budget, so the job, with
# one last 35 s call for a typed failure, stays under the 300 s of Frappe's default queue.
_MAX_SENDS = 4
_MAX_PAUSE_S = 30
_TICK_BUDGET_S = 200
_sleep = time.sleep
_clock = time.monotonic


def run_supplier_balance_poll() -> None:
	"""Scheduler entrypoint: pull, read ERPNext once, report."""
	request_id = new_request_id()
	with report_unhandled(job_name=_JOB, request_id=request_id):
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
	result = _send(client, request, _read(request, request_id).to_wire(), deadline)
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
		return build_report(source, request, read_at=_iso(utc_now()))
	except Exception as exc:
		frappe.logger(_LOGGER).error(
			{
				"event": "supplier_balance.read.failed",
				"request_ref": request.request_ref,
				"detail": scrub(str(exc)),
			}
		)
		capture_tick_error(exc, request_id=request_id, job_name=_JOB)
		return _failed(READ_FAILED)
	finally:
		source.close_snapshot()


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
	transport = auth_circuit_store.guarded_transport(
		settings, job_name=_JOB, request_id=correlation_id, may_probe=False
	)
	return SupplierBalanceClient(transport, correlation_id=correlation_id)
