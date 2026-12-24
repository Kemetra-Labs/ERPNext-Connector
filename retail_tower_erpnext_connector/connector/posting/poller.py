# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""Posting poller — the scheduled entrypoint (Task D, T093) — ⏳ BENCH-VALIDATION.

Registered as a ``scheduler_events`` cron in ``hooks.py``. On each tick it:

  1. builds the posting dependencies (the 012 client over the spec-003 auth, the Frappe-backed
     idempotency store, the signed UOM map, the pre-resolved warehouse map);
  2. pulls posting pages and processes each via the re-P2b :func:`worker.process_page`,
     binding ``post_valid`` to :func:`frappe_glue.post_work_item` (the live submit→ack path);
  3. lets a :class:`worker.PageDegraded` surface as a logged operational alert (the feed carried a
     contract-violating line) — per-item outcomes were already acked, so this does not lose work.

This is the composition root; it imports ``frappe`` and the glue, so it is validated on a bench,
not locally (standing-rules §6). The dependency-construction (auth/config/maps) reads from
Connector Settings + the signed decisions; the exact wiring is finalised at bench time.
"""

from __future__ import annotations

import time

import frappe

from ..job_time_limit import end_job_at_time_limit, silent_after_time_limit
from ..observability.sentry_client import report_unhandled
from ..request_id import new_request_id
from ..scheduling import ensure_posting_poll_logged
from ..text import scrub
from ..tick_summary import TickSummary, queue_wait_seconds, rq_enqueued_at
from . import worker
from .frappe_store import FrappePostingLogStore
from .tick_budget import TickBudget

_LOGGER = "retail_tower_posting"
# A bounded number of pages per tick — the scheduler re-enters on the next cron; idempotency
# makes a mid-loop interruption safe (already-posted items resolve to their recorded documentRef).
_MAX_PAGES_PER_TICK = 20
_CURSOR_KEY = "rt_posting_cursor"
_CURSOR_FIELD = "posting_feed_cursor"


def run_posting_poll() -> None:
	"""Scheduler entrypoint — pull + post + ack one batch of posting pages.

	Conservative by design: bounded pages per tick, no self-retry (a transient ack returns control
	to DP2), and every page's per-item outcomes are recorded before any page-level alert.
	"""
	# RT-39 — one UUID per tick, sent as the X-Request-Id of every call (Backend-Core keeps + echoes
	# it). RT-635 — the same value tags an unhandled tick error in the Connector's Sentry project,
	# so the event matches Backend-Core's log line. The error is re-raised unchanged.
	# RTV-138 — the queue's 300 seconds end the run, and nothing is said about the item being posted.
	request_id = new_request_id()
	with report_unhandled(job_name="posting_poll", request_id=request_id), end_job_at_time_limit():
		_keep_poll_logged()
		_run_posting_tick(request_id)


def _keep_poll_logged() -> None:
	"""RT-1354 — make sure Frappe stamps this job's ``last_execution`` at Start, never at its end.

	Best effort and idempotent (one indexed read; a write only if the flag was off): a failure is a
	warning and never stops the tick. Why and what it costs: :mod:`..scheduling`.
	"""
	try:
		ensure_posting_poll_logged()
	except Exception as exc:
		frappe.logger(_LOGGER).warning(
			{"event": "posting.poll.scheduling.ensure_failed", "reason": scrub(str(exc))}
		)


def _run_posting_tick(request_id: str) -> None:
	# RT-1771 (PERF-CN-01) — one capacity line per tick, on every exit (no-op, skip, stop, raise).
	summary = TickSummary("posting.poll.capacity", request_id, monotonic=_monotonic)
	try:
		with summary.exit_reason():
			_posting_tick(request_id, summary)
	finally:
		summary.emit(frappe.logger(_LOGGER))


def _posting_tick(request_id: str, summary: TickSummary) -> None:
	# RT-58 — never post without the Gate G5 exactly-once indexes (RT-54: a fresh install lacked
	# them and a crash-window replay duplicated the SI and its stock movement). Skip the tick:
	# sales stay pending in DP2 — nothing is rejected, lost or duplicated.
	from ..schema import index_present
	from .index_guard import evaluate

	enqueued_at = _job_enqueued_at()
	summary.queue_wait_s = queue_wait_seconds(enqueued_at, _now())
	guard = evaluate(index_present)
	if not guard.ok:
		summary.stop("guard_missing_index")
		frappe.logger(_LOGGER).error(
			{
				"event": "posting.guard.missing_index",
				"missing": list(guard.missing),
				"detail": scrub(guard.error or ""),
			}
		)
		return

	path = _ready_posting_path(request_id, summary)
	if path is None:
		return
	client, post_valid = path

	def counted_post_valid(work_item) -> None:
		summary.count(post_valid(work_item))

	ack_client = client  # the same 012 client acks invalid items (re-P2b)
	since: str | None = _load_cursor()
	pages = 0
	# RT-1383 — end the run before the next scheduler tick: Frappe refuses to enqueue the poll while the
	# previous run is still going, so a run that overruns the tick leaves a minute without posting.
	# Wall-clock for the deadline (it must match RQ's enqueue time); the monotonic clock for durations,
	# so a clock step cannot make a page look negative or very long.
	run_started_mono = _monotonic()
	budget = TickBudget(enqueued_at=enqueued_at, started_at=_now())
	summary.stop("page_cap")  # replaced below unless the loop runs out of pages
	while pages < _MAX_PAGES_PER_TICK:
		page_started_mono = _monotonic()
		result = worker.process_page(client, ack_client, since=since, post_valid=counted_post_valid)
		page_seconds = _monotonic() - page_started_mono
		_record_page(summary, result, page_seconds)
		# A degraded page is an ALERT, not a retry: every item on it already reached a terminal
		# outcome (posted or acked-rejected), so we ALWAYS advance the cursor — re-pulling would be
		# the forbidden page-level retry of already-acked items (re-P2b). The breach is surfaced as
		# an operational alert so DP2 can fix the feed contract; polling continues.
		if result.degraded:
			frappe.logger(_LOGGER).error(
				{"event": "posting.feed.degraded", "detail": scrub(result.degraded_message or "")}
			)
		pages += 1
		_save_cursor(result.cursor)  # advance regardless of degraded — all items are terminal
		since = result.cursor
		if result.next_page_token is None:
			summary.stop("caught_up")
			break  # caught up — no more pending pages
		# More is pending. Start another page only if one as long as the last would end before the next
		# tick; otherwise stop here. The cursor is already saved, so the next tick resumes after this
		# page: nothing is re-pulled, retried or skipped (the same exit as the page cap).
		if not budget.allows_another_page(now=_now(), last_page_seconds=page_seconds):
			summary.stop("budget")
			# RT-1771: ERROR so the lab keeps it (INFO is dropped outside the dev server).
			frappe.logger(_LOGGER).error(
				{
					"event": "posting.poll.budget_stop",
					"pages": pages,
					"elapsed_s": round(_monotonic() - run_started_mono, 1),
				}
			)
			break


def _record_page(summary: TickSummary, result, page_seconds: float) -> None:
	"""Add one page's sizes to the tick summary (valid items are counted by their own outcome)."""
	rejected = len(result.rejected_refs)
	ack_failed = len(result.ack_failed_refs)
	summary.page(page_seconds, items=result.posted_count + rejected + ack_failed)
	summary.count("feed_invalid_rejected", rejected)
	summary.count("ack_rejected", ack_failed)
	summary.count("degraded_page", 1 if result.degraded else 0)


def _now() -> float:
	return time.time()


def _monotonic() -> float:
	return time.monotonic()


def _job_enqueued_at() -> float | None:
	"""When RQ enqueued this run (epoch seconds), or ``None`` outside a background job.

	Measured from the enqueue, not the start: a queue wait behind other scheduled jobs is part of what
	pushed a run past the next tick (RT-1383). Best effort — the budget then falls back to the start time.
	"""
	return rq_enqueued_at()


def _ready_posting_path(correlation_id: str, summary: TickSummary):
	"""The bound posting path, or ``None`` when this tick must not pull (nothing is lost either way).

	``None`` when the configuration is not ready (``posting.poll.skipped``) or when the RT-379
	Compatibility Profile finds the site incompatible. The profile runs AFTER the G5 guard (composed,
	never a replacement) and before any page is pulled: a critical finding pauses posting and the
	backlog stays in Backend-Core (D2); warnings are recorded and posting continues.
	"""
	try:
		client, post_valid, preflight = _build_posting_path(correlation_id)
	except Exception as exc:  # config/auth not ready — log and skip this tick (no partial work).
		summary.stop("skipped")
		frappe.logger(_LOGGER).warning({"event": "posting.poll.skipped", "reason": scrub(str(exc))})
		return None
	preflight_started = _monotonic()
	try:
		ready = preflight()
	except Exception as exc:  # RT-379: a profile error never lets the tick pull.
		summary.stop("compatibility_failed")
		frappe.logger(_LOGGER).error({"event": "compatibility.failed", "detail": scrub(str(exc))})
		return None
	finally:
		summary.preflight_s = _monotonic() - preflight_started
	if not ready:
		summary.stop("incompatible")
		return None
	return client, post_valid


def _build_posting_path(correlation_id: str):
	"""Construct the 012 client, a bound ``post_valid(work_item)`` callable and the RT-379 preflight.

	Wires: the spec-003-authed PostingFeedClient, the Frappe-backed idempotency store, the signed
	UOM map, and the pre-resolved warehouse map — then binds frappe_glue.post_work_item to them.
	``preflight()`` runs the Compatibility Profile against the SAME parsed maps (no second read).
	Finalised at bench time (reads Connector Settings + signed decisions).
	"""
	from .. import auth_circuit_store
	from . import compatibility_glue
	from .config import require_configured_maps
	from .frappe_glue import post_work_item  # local import: glue imports frappe-only symbols
	from .tender import TenderModeMap
	from .transport import PostingFeedClient
	from .uom import PreResolvedWarehouse, StoreCustomerMap, UomMap

	settings = frappe.get_doc("Connector Settings")  # one read; child tables + Password live here

	# Proactive credential-lifecycle warnings (007 OQ-1 expiry + OQ-2 unlinked): best-effort, BEFORE
	# the posting work. Reuses this single get_doc and never aborts a tick — a working-but-expiring or
	# legacy-unlinked credential should still post while we nudge the operator.
	_warn_credential_lifecycle(settings)

	# Parse the maps, then GATE: a fully-empty required map means the connector is not yet
	# configured (every work-item has a store + >=1 line, so an empty map would 100%-reject). Raise
	# so run_posting_poll catches it → posting.poll.skipped, sales stay pending — NOT mass-rejected
	# to DP2's DLQ (Codex PR #23 P1). A populated-but-incomplete map is NOT gated here: a specific
	# absent key is a genuine per-item terminal rejection downstream (decision-table rows 5/8).
	uom = _load_uom_map(settings)
	warehouse = _load_warehouse_map(settings)
	customer = _load_store_customer_map(settings)
	require_configured_maps(uom=uom, warehouse=warehouse, customer=customer)
	# RT-78 / RT-10 D5 — NOT a required map: an empty one is fine while sales are tender-unknown;
	# a tender-bearing sale with an unmapped method then fails closed per item (validation).
	tender_modes = _load_tender_mode_map(settings)

	# Auth-backed HTTP client to DP2 (spec 003), behind the RT-1429 auth circuit: a refused credential holds
	# the tick back here (a clean skip) instead of failing it, and being reported, every minute.
	transport = silent_after_time_limit(
		auth_circuit_store.guarded_transport(settings, job_name="posting_poll", request_id=correlation_id)
	)
	client = PostingFeedClient(transport, correlation_id=correlation_id)
	store = FrappePostingLogStore()
	uom_map = UomMap(uom)
	warehouses = PreResolvedWarehouse(warehouse)
	customers = StoreCustomerMap(customer)  # F-009
	tenders = TenderModeMap(tender_modes)  # RT-78

	def post_valid(work_item) -> str:
		return post_work_item(
			work_item,
			client=client,
			store=store,
			uom_map=uom_map,
			warehouses=warehouses,
			customers=customers,
			tenders=tenders,
			correlation_id=correlation_id,
		)

	maps = {"uom": uom, "warehouse": warehouse, "customer": customer, "tender": tender_modes}

	def preflight() -> bool:
		return compatibility_glue.run_preflight(settings, maps)

	return client, post_valid, preflight


# --- Connector Settings wiring ---------------------------------------------------------------
# These read the Connector Settings single DocType (base-URL + token + the three mapping child
# tables). A missing base-URL/token raises, which run_posting_poll() catches → logs
# `posting.poll.skipped` and skips the tick (no posting with a half-configured connector). The
# pure parse logic lives in config.py (unit-tested locally); these are the thin frappe shell.


def _warn_credential_lifecycle(settings) -> None:
	"""Emit structured ops alerts for the configured credential's lifecycle (007 OQ-1 + OQ-2).

	Two advisory, best-effort checks over the TOTAL pure helpers (decision + exception policy
	unit-tested locally; only the field reads + log are bench-only here):
	  - OQ-1 — :func:`credential_lifecycle.build_expiry_warning`: near/past expiry → request rotation.
	  - OQ-2 — :func:`credential_lifecycle.check_registration_link`: a token set but no recorded
	    registration ref is a legacy UNLINKED credential (mirrors the US4 server-side link, E-4).
	    Warn-only — it still works until US4 enforcement is live (E-5), and the cutover legitimately
	    sets the token before the registration ref, so this NEVER blocks.

	Neither helper raises — a malformed warn-days comes back as a ``warn_check_failed`` payload — so
	an advisory warning never aborts a posting tick. The outer ``try/except`` guards only an
	irreducible frappe read failure (e.g. a corrupt stored timestamp). For the link check the token's
	PRESENCE (a bool) is passed, never the token value (S-1 / Gate G4); ``scrub`` scrubs every detail.
	"""
	from .credential_lifecycle import build_expiry_warning, check_registration_link

	try:
		token_present = bool((settings.get_password("dp2_token") or "").strip())
		payloads = [
			build_expiry_warning(
				now=frappe.utils.now_datetime(),
				expires_at=settings.dp2_credential_expires_at,
				warn_days_raw=getattr(settings, "dp2_credential_warn_days", None),
				credential_id=settings.dp2_credential_id,
			),
			check_registration_link(
				token_present=token_present,
				registration_id=settings.dp2_connector_registration_id,
			),
		]
	except Exception as exc:  # irreducible frappe read failure — advisory only, never stop posting.
		frappe.logger(_LOGGER).warning(
			{"event": "posting.credential.warn_check_failed", "reason": scrub(str(exc))}
		)
		return
	for payload in payloads:
		if payload is not None:
			payload["detail"] = scrub(payload["detail"])
			frappe.logger(_LOGGER).warning(payload)


def _load_uom_map(settings) -> dict:
	from .config import parse_uom_map

	return parse_uom_map(settings.uom_map)


def _load_warehouse_map(settings) -> dict:
	from .config import parse_warehouse_map

	return parse_warehouse_map(settings.warehouse_map)


def _load_store_customer_map(settings) -> dict:
	from .config import parse_store_customer_map

	return parse_store_customer_map(settings.store_customer_map)


def _load_tender_mode_map(settings) -> dict:
	from .config import parse_tender_mode_map

	return parse_tender_mode_map(settings.tender_mode_map)


def _load_cursor() -> str | None:
	# RT-883: persisted in Connector Settings; the cache is a read-through fast path.
	from ..feed_state import load

	return load(_CURSOR_KEY, _CURSOR_FIELD)


def _save_cursor(cursor: str) -> None:
	from ..feed_state import save

	save(_CURSOR_KEY, _CURSOR_FIELD, cursor)
