# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1771 (PERF-CN-01) — one capacity summary line per scheduler tick.

The posting poll (every minute) and the two */5 polls (bin-view, stock import) each end every tick by
logging ONE record that says how much the tick did and why it stopped: the RQ queue wait, pages, items,
outcome counts, ``stopped_by``, the longest page and the preflight time. The k6 campaign (RT-1474) and
the RT-317 lag analysis read these lines to see where the posting ceiling is.

Level: ERROR. Frappe sets ``frappe.logger()`` to ERROR outside the dev server, so INFO and WARNING never
reach a lab or production log (the RT-49 convention, see ``posting.compatibility_glue``). The record is
an operational measurement, not a failure; its ``event`` name (``<poll>.capacity``) is what a reader
filters on.

What the record may hold: numbers, ``None``, the tick's own ``request_id`` (a UUID this Connector made)
and closed-set words (``stopped_by``, outcome names). Never an exception text, a cursor, a reference or a
payload: :meth:`TickSummary.record` drops any value that is not one of those, so a later edit cannot leak a
secret through this line. Frappe-free, so it is unit-tested locally.
"""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC

from .auth_circuit import AuthCircuitOpen, AuthRefused
from .job_time_limit import JobTimeLimit

# The words a summary may carry (``stopped_by`` and outcome names): short lower-case identifiers.
_WORD = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_OTHER = "other"


def word(value: object) -> str:
	"""``value`` when it is a short closed-set identifier, else ``"other"`` (never free text)."""
	return value if isinstance(value, str) and _WORD.fullmatch(value) else _OTHER


def rq_enqueued_at() -> float | None:
	"""When RQ enqueued the current job (epoch seconds), or ``None`` outside a background job.

	Best effort, never raises. RQ stores a naive UTC datetime; an aware one is used as is.
	"""
	try:
		from rq import get_current_job

		job = get_current_job()
		enqueued = getattr(job, "enqueued_at", None)
		if enqueued is None:
			return None
		if enqueued.tzinfo is None:
			enqueued = enqueued.replace(tzinfo=UTC)
		return enqueued.timestamp()
	except Exception:
		return None


def in_rq_job() -> bool:
	"""Whether this process is running a queued job, which has a time limit. A bench console has none."""
	try:
		from rq import get_current_job

		return get_current_job() is not None
	except Exception:
		return True


def queue_wait_seconds(enqueued_at: float | None, started_at: float) -> float | None:
	"""Seconds the job waited in the RQ queue, or ``None`` when the enqueue time is unknown."""
	if enqueued_at is None or not math.isfinite(enqueued_at):
		return None
	return round(started_at - enqueued_at, 1)


class TickSummary:
	"""The counters of one tick and the record that reports them."""

	def __init__(
		self, event: str, request_id: str, *, monotonic: Callable[[], float] = time.monotonic
	) -> None:
		self._event = event
		self._request_id = request_id
		self._monotonic = monotonic
		self._started = monotonic()
		self.stopped_by = "error"  # replaced on every normal exit; left only when the tick raised
		self.queue_wait_s: float | None = None
		self.preflight_s: float | None = None
		self.pages = 0
		self.items = 0
		self.max_page_s = 0.0
		self.outcomes: dict[str, int] = {}

	def stop(self, reason: str) -> None:
		self.stopped_by = word(reason)

	@contextmanager
	def exit_reason(self) -> Iterator[None]:
		"""Name a raised exit, then re-raise it unchanged.

		Put it INSIDE ``report_unhandled``: that ends an open auth circuit quietly (RT-1429), so only here
		is the cause still visible. An open circuit or a refused credential is not a capacity error.
		"""
		try:
			yield
		except AuthCircuitOpen:
			self.stop("auth_circuit_open")
			raise
		except AuthRefused:
			self.stop("auth_refused")
			raise
		except JobTimeLimit:
			self.stop("time_limit")
			raise
		except Exception:
			self.stop("error")
			raise

	def count(self, outcome: object, n: int = 1) -> None:
		if n:
			key = word(outcome)
			self.outcomes[key] = self.outcomes.get(key, 0) + n

	def page(self, seconds: float, items: int) -> None:
		self.pages += 1
		self.items += items
		self.max_page_s = max(self.max_page_s, seconds)

	def record(self) -> dict:
		"""The log record: numbers, ``None``, the request id and closed-set words only."""
		record = {
			"event": self._event,
			"request_id": self._request_id,
			"stopped_by": word(self.stopped_by),
			"queue_wait_s": _number(self.queue_wait_s),
			"preflight_s": _number(self.preflight_s),
			"pages": int(self.pages),
			"items": int(self.items),
			"max_page_s": _number(self.max_page_s),
			"elapsed_s": _number(self._monotonic() - self._started),
		}
		record.update({f"outcome_{word(k)}": int(v) for k, v in sorted(self.outcomes.items())})
		return record

	def emit(self, logger) -> None:
		"""Log the record at ERROR (the level a production bench keeps). Never raises."""
		try:
			logger.error(self.record())
		except Exception:
			pass  # a summary must never fail the tick or hide the tick's own exception


def _number(value: float | None) -> float | None:
	if value is None or isinstance(value, bool) or not isinstance(value, int | float):
		return None
	return round(float(value), 2) if math.isfinite(value) else None
