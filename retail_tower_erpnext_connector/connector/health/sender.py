# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""Heartbeat sender — the scheduled entrypoint (RT-564) — BENCH-VALIDATION.

Registered as its own ``scheduler_events`` cron job in ``hooks.py``, every minute. Backend-Core
marks an instance ``stale`` 5 minutes after its last heartbeat (spec 020), so a one-minute beat
leaves room for several missed or slow ticks before the verdict flips.

On each tick it:

  1. builds the heartbeat client over the auth-backed transport the pollers already use
     (Connector Settings ``dp2_base_url`` + ``dp2_token`` via ``get_password``, sent as
     ``Authorization: Bearer``); an unconfigured connector skips the tick;
  2. sends ``connectorReportHeartbeat`` with the contract's self-reported fields the connector can
     state truthfully: ``connectorVersion`` (the app version), ``erpnextReachable`` (whether this
     ERPNext site's database answers a trivial query; the connector runs inside the site, so that
     is what reaching ERPNext means for it) and ``sourceClockAt`` (provenance only).
     ``backlogIndicator`` is left out: the posting backlog lives in Backend-Core and the connector
     has no count of it, and the contract makes every field optional.

FAILS QUIETLY AND OBSERVABLY. Every failure — configuration, transport, a refused or rejected
heartbeat — ends in one structured log line and the job returns normally; nothing is re-raised and
nothing is retried within the tick (the next minute's beat is the retry). The heartbeat is a
separate scheduled job that shares no work state with the posting or bin-view pollers, so a failing
heartbeat never blocks, delays or alters posting. The one thing it shares with them is the RT-1429 auth
circuit: they all use the same Backend-Core credential, so a refusal seen by any of them holds back all
of them (the heartbeat included) until the next probe, and the first heartbeat after a deploy is the
start-up credential check. Log lines carry the error class, the HTTP status
and error code, and a scrubbed message only — never the token or a request header.

This is the composition root; it imports ``frappe``, so it is validated on a bench, not locally
(standing-rules §6). The request body and status handling live in :mod:`.heartbeat` (pure,
unit-tested); this shell is exercised locally against a frappe stand-in.
"""

from __future__ import annotations

from datetime import UTC, datetime

import frappe

from ..request_id import new_request_id
from ..text import scrub
from .back_dated_role import UNKNOWN, BackDatedRole, assess_back_dated_role
from .heartbeat import (
	HeartbeatClient,
	HeartbeatError,
	HeartbeatRejected,
	HeartbeatReport,
	HeartbeatUnauthorized,
	advertised_work_item_kinds,
	format_source_clock,
)

_LOGGER = "retail_tower_heartbeat"


def run_heartbeat() -> None:
	"""Scheduler entrypoint — send one heartbeat. Never raises an ``Exception``."""
	# RT-39 — one UUID per tick, sent as the X-Request-Id and logged, so a failure line matches
	# Backend-Core's log line for the same call.
	request_id = new_request_id()
	try:
		_send_heartbeat(request_id)
	except HeartbeatUnauthorized as exc:
		# The credential is refused: posting with it fails too, so this needs an operator.
		_log_refusal("error", "connector.heartbeat.unauthorized", request_id, exc)
	except HeartbeatRejected as exc:
		# A 400 means the body broke the contract — a connector defect, not a transient fault.
		_log_refusal("error", "connector.heartbeat.rejected", request_id, exc)
	except HeartbeatError as exc:
		_log_refusal("warning", "connector.heartbeat.failed", request_id, exc)
	except Exception as exc:  # transport / unexpected — the next tick is the retry.
		frappe.logger(_LOGGER).warning(
			{
				"event": "connector.heartbeat.failed",
				"request_id": request_id,
				"error_class": type(exc).__name__,
				"detail": scrub(str(exc)),
			}
		)


def probe_credential(secret: str) -> int | None:
	"""RT-1362 S3: send one heartbeat authenticated with ``secret`` alone and return Backend-Core's HTTP
	status, or ``None`` when there was no answer (configuration, transport). No auth circuit and no
	slot logic: the provisioner asks whether a credential still staged in the PENDING slot is now
	Backend-Core's current one (2xx) or revoked (401/403) before it replaces it. Never raises."""
	from .. import http_transport

	request_id = new_request_id()
	try:
		transport = http_transport.build_probe_transport(frappe.get_doc("Connector Settings"), secret)
		HeartbeatClient(transport, correlation_id=request_id).report(_report())
	except HeartbeatError as exc:
		return exc.status
	except Exception as exc:  # no answer: the caller treats the slot as undetermined
		frappe.logger(_LOGGER).warning(
			{
				"event": "connector.heartbeat.probe_failed",
				"request_id": request_id,
				"error_class": type(exc).__name__,
			}
		)
		return None
	return 200


def _report() -> HeartbeatReport:
	return HeartbeatReport(
		connector_version=_connector_version(),
		erpnext_reachable=_erpnext_reachable(),
		source_clock_at=format_source_clock(datetime.now(UTC)),
		accepted_work_item_kinds=advertised_work_item_kinds(opening_writer_ready=_opening_writer_ready()),
		back_dated_role=_back_dated_role(),
		site_timezone=_site_timezone(),
	)


def _site_timezone() -> str | None:
	"""RTV-44: the site's time zone, from the same place the posting clock reads it (``posting/frappe_glue``), because
	Backend-Core allows a stock count only while that zone and the store's keep the same time. A value it cannot
	send is left out, so the beat still goes out and counts stay off. Never raises."""
	try:
		zone = str(frappe.utils.get_system_timezone() or "")
	except Exception as exc:
		frappe.logger(_LOGGER).warning(
			{"event": "connector.heartbeat.site_timezone_unreadable", "error_class": type(exc).__name__}
		)
		return None
	return zone if 1 <= len(zone) <= 64 else None


def _opening_writer_ready() -> bool:
	"""RT-1703: whether this site holds the opening write identity. A read failure advertises no opening kind."""
	from ..posting.opening_writer import writer_ready

	try:
		return writer_ready()
	except Exception:
		return False


def _send_heartbeat(request_id: str) -> None:
	try:
		client = _build_client(request_id)
	except Exception as exc:  # config/auth not ready — skip the beat, like the pollers do.
		frappe.logger(_LOGGER).warning(
			{"event": "connector.heartbeat.skipped", "request_id": request_id, "reason": scrub(str(exc))}
		)
		return
	ack = client.report(_report())
	frappe.logger(_LOGGER).debug(
		{
			"event": "connector.heartbeat.sent",
			"request_id": request_id,
			"acknowledged_at": ack.acknowledged_at,
		}
	)


def _build_client(correlation_id: str) -> HeartbeatClient:
	"""The heartbeat client over the pollers' auth-backed transport (Gate G4 — token via get_password).

	Raises when ``dp2_base_url`` or ``dp2_token`` is unset, so the tick skips cleanly.
	"""
	from .. import auth_circuit_store  # the shared auth-backed transport, behind the RT-1429 auth circuit

	settings = frappe.get_doc("Connector Settings")
	transport = auth_circuit_store.guarded_transport(
		settings, job_name="heartbeat", request_id=correlation_id
	)
	return HeartbeatClient(transport, correlation_id=correlation_id)


def _connector_version() -> str:
	from ... import __version__

	return __version__


def _erpnext_reachable() -> bool:
	"""Self-report: does this ERPNext site's database answer? Never raises."""
	try:
		frappe.db.sql("SELECT 1")
	except Exception:
		return False
	return True


def _back_dated_role() -> BackDatedRole:
	"""RT-1427 — may the ERP user this Connector posts as back-date stock documents? READ-ONLY.

	Reads Stock Settings and the ``Has Role`` rows of the allowed role (no write, no document), and
	judges them by ERPNext's own rule (:func:`assess_back_dated_role`). Any failure reports
	``unknown``, never ``verified``; the beat still goes out.
	"""
	checked_at = format_source_clock(datetime.now(UTC))
	try:
		role = frappe.db.get_single_value(
			"Stock Settings", "role_allowed_to_create_edit_back_dated_transactions"
		)
		holders = (
			frappe.get_all("Has Role", filters={"role": role, "parenttype": "User"}, pluck="parent")
			if role
			else []
		)
		status = assess_back_dated_role(allowed_role=role, role_holders=holders, user=frappe.session.user)
	except Exception:
		status = UNKNOWN
	return BackDatedRole(status=status, checked_at=checked_at)


def _log_refusal(level: str, event: str, request_id: str, exc: HeartbeatError) -> None:
	getattr(frappe.logger(_LOGGER), level)(
		{"event": event, "request_id": request_id, "status": exc.status, "code": exc.code}
	)
