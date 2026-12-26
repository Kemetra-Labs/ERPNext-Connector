# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""Heartbeat request body + client for Backend-Core ``connectorReportHeartbeat`` (spec 020).

Contract: ``services/backend-core/packages/contracts/openapi/erpnext-connector/connector-health.yaml``
(``POST /api/connector/v1/erpnext/health/heartbeat``, ``connectorBearer``). The body is
``HeartbeatReport`` with ``additionalProperties: false`` and ALL fields optional:

  - ``connectorVersion``  string, 1..64 chars;
  - ``backlogIndicator``  integer, 0..2147483647 (int4);
  - ``erpnextReachable``  boolean — the connector's own self-report;
  - ``sourceClockAt``     date-time — provenance only; Backend-Core's own clock decides liveness;
  - ``acceptedWorkItemKinds`` the posting work-item kinds this Connector accepts (RT-1427);
  - ``backDatedRole``     ``{status: verified|missing|unknown, checkedAt}`` (RT-1427);
  - ``siteTimezone``      string, 1..64 chars — the ERPNext site's time zone (RTV-44).

The connector identity and tenant come from the bearer on Backend-Core's side, never the body, so
this module sends no identity field and nothing outside that list. A 200 returns ``HeartbeatAck``
(``acknowledgedAt``, and ``credentialRenewalDue`` when the credential should be renewed); 400 is ``validation_error``, 401 the non-disclosing auth refusal, 500
``system_failure``.

The HTTP mechanism is the injected :class:`HttpTransport` (the auth-backed transport the pollers
use, or a fake in unit tests). Pure Python, NO frappe.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from ..http_transport import HttpTransport
from ..posting.contracts import WORK_ITEM_KINDS
from ..text import error_code
from .back_dated_role import BackDatedRole

# Kinds this build accepts but must not advertise on any site: a kind `connector-health.yaml` does not list, which
# Backend-Core would refuse in a heartbeat. None now (RTV-172 listed `drawer_cash` and `stock_write_off`).
HELD_BACK_KINDS: frozenset[str] = frozenset()

# RT-1703: the opening kinds post as the opening write identity, so a site advertises them only once the provisioner
# has created that identity there (connector-health 1.5.0-draft lists them). Backend-Core emits them only for a lab or
# synthetic tenant whose heartbeat lists both (RT-1702).
OPENING_KINDS: frozenset[str] = frozenset({"opening_stock", "opening_ledger"})


def advertised_work_item_kinds(
	*, opening_writer_ready: bool = False, drawer_cash_writer_ready: bool = False
) -> tuple[str, ...]:
	"""The ``acceptedWorkItemKinds`` this Connector reports: every kind it accepts and can post on this site.

	RT-1519: connector-health 1.3.0-draft lists the transfer kinds; 1.4.0-draft (RT-1691) lists the purchase kinds,
	which this Connector posts since RT-1692; 1.5.0-draft (RT-1703) lists the opening kinds, reported only when
	``opening_writer_ready`` (the site holds the opening write identity); 1.8.0-draft (RTV-172) lists
	``stock_write_off``, and ``drawer_cash``, reported only when ``drawer_cash_writer_ready`` (the site holds the
	drawer cash write identity). ``HELD_BACK_KINDS`` are never reported.
	"""
	held = HELD_BACK_KINDS | (frozenset() if opening_writer_ready else OPENING_KINDS)
	if not drawer_cash_writer_ready:
		held |= {"drawer_cash"}
	return tuple(sorted(WORK_ITEM_KINDS - held))


# spec-003 substrate: the request_id correlation travels on every call (RT-39).
CORRELATION_HEADER = "X-Request-Id"
HEARTBEAT_PATH = "/api/connector/v1/erpnext/health/heartbeat"

_VERSION_MAX_LEN = 64
_TIMEZONE_MAX_LEN = 64
_CODE_LIMIT = 64  # characters of a refusal code kept on HeartbeatError
_INT4_MAX = 2147483647


class HeartbeatError(Exception):
	"""Backend-Core did not accept the heartbeat. Carries only the HTTP status and error code."""

	def __init__(self, status: int, code: str) -> None:
		super().__init__(f"heartbeat refused: status {status}, code {code}")
		self.status = status
		self.code = code


class HeartbeatUnauthorized(HeartbeatError):
	"""401 — the connector credential is missing, invalid, expired, revoked or unlinked."""


class HeartbeatRejected(HeartbeatError):
	"""400 ``validation_error`` — the body broke the strict ``HeartbeatReport`` schema."""


@dataclass(frozen=True)
class HeartbeatReport:
	"""The self-reported fields of one heartbeat. ``None`` fields are left out of the body."""

	connector_version: str | None = None
	backlog_indicator: int | None = None
	erpnext_reachable: bool | None = None
	source_clock_at: str | None = None
	accepted_work_item_kinds: tuple[str, ...] | None = None
	back_dated_role: BackDatedRole | None = None
	site_timezone: str | None = None

	def to_wire(self) -> dict:
		"""The ``HeartbeatReport`` body: only contract keys, only set fields, within bounds.

		Raises ``ValueError`` on a value Backend-Core would reject, so a bad report fails here
		instead of as a 400.
		"""
		body: dict = {}
		if self.connector_version is not None:
			version = str(self.connector_version).strip()
			if not 1 <= len(version) <= _VERSION_MAX_LEN:
				raise ValueError(f"connectorVersion must be 1..{_VERSION_MAX_LEN} characters")
			body["connectorVersion"] = version
		if self.backlog_indicator is not None:
			backlog = self.backlog_indicator
			if isinstance(backlog, bool) or not isinstance(backlog, int) or not 0 <= backlog <= _INT4_MAX:
				raise ValueError(f"backlogIndicator must be an integer in 0..{_INT4_MAX}")
			body["backlogIndicator"] = backlog
		if self.erpnext_reachable is not None:
			if not isinstance(self.erpnext_reachable, bool):
				raise ValueError("erpnextReachable must be a boolean")
			body["erpnextReachable"] = self.erpnext_reachable
		if self.source_clock_at is not None:
			body["sourceClockAt"] = self.source_clock_at
		body.update(self._count_evidence_wire())
		return body

	def _count_evidence_wire(self) -> dict:
		"""RT-1427: the accepted kinds and the back-dated role, and RTV-44: the site's zone, validated like the rest."""
		body: dict = {}
		if self.accepted_work_item_kinds is not None:
			kinds = sorted(set(self.accepted_work_item_kinds))
			if not set(kinds) <= WORK_ITEM_KINDS:
				raise ValueError(f"acceptedWorkItemKinds must be within {sorted(WORK_ITEM_KINDS)}")
			body["acceptedWorkItemKinds"] = kinds
		if self.back_dated_role is not None:
			body["backDatedRole"] = self.back_dated_role.to_wire()
		if self.site_timezone is not None:
			if (
				not isinstance(self.site_timezone, str)
				or not 1 <= len(self.site_timezone) <= _TIMEZONE_MAX_LEN
			):
				raise ValueError(f"siteTimezone must be 1..{_TIMEZONE_MAX_LEN} characters")
			body["siteTimezone"] = self.site_timezone
		return body


@dataclass(frozen=True)
class HeartbeatAck:
	"""Backend-Core's acknowledgement: its own server-clock time for the recorded heartbeat, and whether this
	Connector should renew its credential now (RTV-119; absent from an earlier Backend-Core)."""

	acknowledged_at: str | None
	credential_renewal_due: bool = False


def format_source_clock(moment: datetime) -> str:
	"""An aware datetime as ISO-8601 UTC with milliseconds and a trailing ``Z``.

	Backend-Core validates ``sourceClockAt`` with Zod ``string().datetime()``, which accepts the
	``Z`` form and rejects a ``+00:00`` offset.
	"""
	if moment.tzinfo is None:
		raise ValueError("source clock must be timezone-aware")
	utc = moment.astimezone(UTC)
	return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"


class HeartbeatClient:
	"""Sends ``connectorReportHeartbeat`` over an injected :class:`HttpTransport`."""

	def __init__(self, transport: HttpTransport, *, correlation_id: str) -> None:
		self._transport = transport
		self._correlation_id = correlation_id

	def report(self, report: HeartbeatReport) -> HeartbeatAck:
		"""POST one heartbeat. 200 → :class:`HeartbeatAck`; anything else raises."""
		resp = self._transport.post(
			HEARTBEAT_PATH,
			json=report.to_wire(),
			headers={CORRELATION_HEADER: self._correlation_id},
		)
		return _interpret(resp)


def _interpret(resp: object) -> HeartbeatAck:
	if not hasattr(resp, "status"):
		# A simple transport returns a plain body dict — treat it as a 200.
		return _ack(resp)
	status = resp.status  # type: ignore[attr-defined]
	body = getattr(resp, "body", {}) or {}
	if status == 200:
		return _ack(body)
	if status == 401:
		raise HeartbeatUnauthorized(status, error_code(body, "unauthorized", flat=False, limit=_CODE_LIMIT))
	if status == 400:
		raise HeartbeatRejected(status, error_code(body, "validation_error", flat=False, limit=_CODE_LIMIT))
	raise HeartbeatError(status, error_code(body, "unexpected_status", flat=False, limit=_CODE_LIMIT))


def _ack(body: object) -> HeartbeatAck:
	if not isinstance(body, dict):
		return HeartbeatAck(acknowledged_at=None)
	value = body.get("acknowledgedAt")
	return HeartbeatAck(
		acknowledged_at=None if value is None else str(value),
		credential_renewal_due=body.get("credentialRenewalDue") is True,
	)
