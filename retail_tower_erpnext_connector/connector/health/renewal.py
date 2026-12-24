# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-119: the client of ``connectorRenewCredential`` (``erpnext-connector/credential-renewal.yaml``).

The heartbeat answer says when to renew; this call asks for the replacement of the credential it is
authenticated with. The answer holds the replacement's secret once, so nothing here logs a body or puts
one in an error, and :class:`RenewedCredential` shows no secret. Pure Python, NO frappe.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from ..credential_slots import parse_utc
from ..http_transport import HttpTransport
from ..text import error_code

RENEW_PATH = "/api/connector/v1/erpnext/credential/renew"
CORRELATION_HEADER = "X-Request-Id"
_CODE_LIMIT = 64
_NOTHING_ISSUED = 409
# The code of a 409 that only means "wait": the last replacement was issued less than an hour ago.
RECENTLY_ISSUED = "renewal_recently_issued"


class RenewalError(Exception):
	"""No usable replacement came back. Carries the HTTP status and an error code, never the body."""

	def __init__(self, status: int, code: str) -> None:
		super().__init__(f"credential renewal failed: status {status}, code {code}")
		self.status = status
		self.code = code


class RenewalNotIssued(RenewalError):
	"""409: ``renewal_recently_issued``, or ``renewal_not_due``. The current credential keeps working."""


@dataclass(frozen=True)
class RenewedCredential:
	"""The replacement, as Backend-Core issued it."""

	credential_id: str
	registration_id: str
	secret: str = field(repr=False)
	issued_at: str
	expires_at: str

	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> RenewedCredential:
		return cls(
			credential_id=_text(wire, "credentialId"),
			registration_id=_text(wire, "registrationId"),
			secret=_text(wire, "secret"),
			issued_at=_utc(wire, "issuedAt"),
			expires_at=_utc(wire, "expiresAt"),
		)


def _text(wire: Mapping[str, object], key: str) -> str:
	value = wire[key]
	if not isinstance(value, str) or not value:
		raise ValueError(
			f"RenewedCredential.{key} must be a non-empty string"
		)  # the name only, never the value
	return value


def _utc(wire: Mapping[str, object], key: str) -> str:
	value = _text(wire, key)
	if parse_utc(value) is None:
		raise ValueError(f"RenewedCredential.{key} is not a time with a zone")
	return value


class RenewalClient:
	"""Sends ``connectorRenewCredential`` over the auth-backed transport."""

	def __init__(self, transport: HttpTransport, *, correlation_id: str) -> None:
		self._transport = transport
		self._correlation_id = correlation_id

	def renew(self) -> RenewedCredential:
		"""201 → the replacement; 409 → :class:`RenewalNotIssued`; anything else → :class:`RenewalError`."""
		resp = self._transport.post(RENEW_PATH, json={}, headers={CORRELATION_HEADER: self._correlation_id})
		status = resp.status  # type: ignore[attr-defined]
		body = resp.body if isinstance(resp.body, dict) else {}  # type: ignore[attr-defined]
		if status == 201:
			try:
				return RenewedCredential.from_wire(body)
			except (KeyError, ValueError) as exc:
				# "from None": the cause must not carry the parsed body anywhere.
				raise RenewalError(status, f"malformed_answer_{type(exc).__name__}") from None
		code = error_code(body, "unexpected_status", flat=False, limit=_CODE_LIMIT)
		raise (RenewalNotIssued if status == _NOTHING_ISSUED else RenewalError)(status, code)
