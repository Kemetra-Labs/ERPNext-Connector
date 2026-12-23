# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""Pull/report transport for Backend-Core's supplier balance feed (``supplier-balance-feed.yaml``, RTV-42).

  - ``supplierBalancePullRequests`` (GET, no cursor): the tenant's open request, or none;
  - ``supplierBalanceSubmitReport`` (POST): the reading or a typed failure, under ``supbal-{requestRef}``.

The HTTP mechanism is the shared :class:`~..http_transport.HttpTransport`. NO frappe.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..http_transport import HttpTransport
from ..text import error_code
from .contracts import SupplierBalanceRequest

CORRELATION_HEADER = "X-Request-Id"
IDEMPOTENCY_HEADER = "Idempotency-Key"

_PULL_PATH = "/api/connector/v1/erpnext/supplier-balance-requests"
_REPORT_PATH_TEMPLATE = "/api/connector/v1/erpnext/supplier-balance-requests/{request_ref}/report"

RECORDED = "recorded"
INVALID = "invalid"  # 400: nothing recorded, the key is free again
TOO_LARGE = "too_large"  # 413: refused before validation, nothing recorded
SETTLED = "settled"  # 409 or 404: this request is over for the Connector
BUSY = "busy"  # 425 or 503: send the same body again after a pause
_OUTCOMES = {200: RECORDED, 201: RECORDED, 400: INVALID, 404: SETTLED, 409: SETTLED, 413: TOO_LARGE}
_BUSY_STATUSES = (425, 503)
_DEFAULT_RETRY_AFTER_S = 2


@dataclass(frozen=True)
class ReportResult:
	"""How Backend-Core answered a report. ``code`` is its error code, for the log."""

	outcome: str
	code: str = ""
	retry_after_s: int = 0


def idempotency_key(request_ref: str) -> str:
	return f"supbal-{request_ref}"


class SupplierBalanceClient:
	"""Consumes the feed over an injected transport."""

	def __init__(self, transport: HttpTransport, *, correlation_id: str) -> None:
		self._transport = transport
		self._correlation_id = correlation_id

	def pull_request(self) -> SupplierBalanceRequest | None:
		"""The wanted reading, or ``None``: nothing is wanted, or this Backend-Core does not serve the feed yet."""
		try:
			raw = self._transport.get(
				_PULL_PATH, params={}, headers={CORRELATION_HEADER: self._correlation_id}
			)
		except Exception as exc:
			# The shared transport raises on an error status (``raise_for_status``).
			if getattr(getattr(exc, "response", None), "status_code", None) == 404:
				return None
			raise
		items = raw["items"]
		return SupplierBalanceRequest.from_wire(items[0]) if items else None

	def report(self, request_ref: str, body: dict) -> ReportResult:
		"""POST one report body; an unexpected status raises (the next tick starts again)."""
		resp = self._transport.post(
			_REPORT_PATH_TEMPLATE.format(request_ref=request_ref),
			json=body,
			headers={
				CORRELATION_HEADER: self._correlation_id,
				IDEMPOTENCY_HEADER: idempotency_key(request_ref),
			},
		)
		status = resp.status  # type: ignore[attr-defined]
		code = error_code(getattr(resp, "body", None), "", flat=True, limit=64)
		if status in _BUSY_STATUSES:
			return ReportResult(BUSY, code, _retry_after(getattr(resp, "headers", None) or {}))
		if status not in _OUTCOMES:
			raise RuntimeError(f"unexpected supplier balance report status {status}")
		return ReportResult(_OUTCOMES[status], code)


def _retry_after(headers: dict) -> int:
	value = next((v for k, v in headers.items() if k.lower() == "retry-after"), None)
	return int(value) if value is not None and str(value).isdigit() else _DEFAULT_RETRY_AFTER_S
