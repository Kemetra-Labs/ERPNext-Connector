# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-138 — the job queue's time limit ends a job; it is never an answer about the item being posted.

RQ gives a job a number of seconds and then raises ``JobTimeoutException`` at whatever line is running (a
``SIGALRM`` handler). It is an ordinary ``Exception``, and it is raised once. So any ``except Exception`` on the
way, in a posting leg, in a port or in ERPNext itself, took it for a problem with that one document: a good sale
was told ``permanently_rejected``, and the job went on with no limit at all.

:func:`end_job_at_time_limit` changes what is raised while a job runs: :class:`JobTimeLimit`, a
``BaseException``, which those handlers let through (the ``except BaseException`` blocks that undo a half-made
document still run). At the edge of the job it becomes RQ's own exception again, so Frappe rolls the run back,
marks it Failed and logs it as it does today. Nothing was said about the item, so Backend-Core offers it again.

:func:`silent_after_time_limit` closes the ways the limit can still get lost: Python drops an exception raised
inside a finaliser, and an undo that fails raises its own error instead. The second is not rare: when the limit
hits between a query and the reading of its rows, the database connection refuses every later statement, the undo
included ("Commands out of sync"). The transport it wraps refuses every call once the limit was reached, so no
answer can be sent after it. Nothing is saved on such a connection either; Frappe's own rollback fails on it too,
so that run may have no Failed line in the Scheduled Job Log.

Frappe-free. Without a limit (a bench console, a unit test, a thread) nothing changes.
"""

from __future__ import annotations

import signal
import threading
from collections.abc import Iterator
from contextlib import contextmanager


class JobTimeLimit(BaseException):
	"""The job's time is up. Not an ``Exception`` on purpose: no handler may turn it into an outcome."""


class _Limit:
	"""The limit of the job this process is running (a worker process runs one job at a time)."""

	reached: Exception | None = None


@contextmanager
def end_job_at_time_limit() -> Iterator[None]:
	"""Inside the block the queue's time limit is :class:`JobTimeLimit`; outside it, what the queue raised."""
	_Limit.reached = None
	try:
		with _limit_signal_translated():
			yield
	except JobTimeLimit as limit:
		if _Limit.reached is None:
			raise
		raise _Limit.reached from limit  # the queue's own exception; the cause shows where the job was
	finally:
		_Limit.reached = None


@contextmanager
def _limit_signal_translated() -> Iterator[None]:
	alarm = getattr(signal, "SIGALRM", None)  # Windows has none
	queue_handler = signal.getsignal(alarm) if alarm is not None else None
	if not callable(queue_handler) or threading.current_thread() is not threading.main_thread():
		yield
		return

	def on_alarm(signum, frame) -> None:
		try:
			queue_handler(signum, frame)
		except Exception as exc:
			_Limit.reached = exc
		if _Limit.reached is not None:
			raise JobTimeLimit(str(_Limit.reached))

	signal.signal(alarm, on_alarm)
	try:
		yield
	finally:
		signal.signal(alarm, queue_handler)


def silent_after_time_limit(transport):
	"""``transport``, except that every call raises :class:`JobTimeLimit` once the limit was reached."""
	return _SilentAfterTimeLimit(transport)


class _SilentAfterTimeLimit:
	def __init__(self, transport) -> None:
		self._transport = transport

	def get(self, path, *, params, headers):
		stop_if_reached()
		return self._transport.get(path, params=params, headers=headers)

	def post(self, path, *, json, headers):
		stop_if_reached()
		return self._transport.post(path, json=json, headers=headers)


def time_limit_reached() -> bool:
	"""Whether the job's time is up, also when an ordinary error has replaced :class:`JobTimeLimit` since."""
	return _Limit.reached is not None


def stop_if_reached() -> None:
	if time_limit_reached():
		raise JobTimeLimit(str(_Limit.reached))
