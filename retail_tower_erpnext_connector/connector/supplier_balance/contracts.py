# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""Wire shapes of Backend-Core's supplier balance feed (``supplier-balance-feed.yaml`` 1.0.0-draft, RTV-42).

Class names are the contract's schema names. The feed item is parsed tolerantly (an additive field never stops
a reading); what the Connector sends is built here, exactly as the strict report schema wants it. NO frappe.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

RESULT_TOO_LARGE = "result_too_large"
READ_FAILED = "read_failed"
_CONTRACT_MAX_ROWS = 10000


def _text(wire: Mapping[str, object], key: str) -> str:
	value = wire[key]
	if not isinstance(value, str) or not value:
		raise ValueError(f"SupplierBalanceRequest.{key} must be a non-empty string")
	return value


@dataclass(frozen=True)
class SupplierBalanceRequest:
	"""One wanted reading."""

	request_ref: str
	requested_at: str
	expires_at: datetime
	currency_code: str
	max_rows: int

	@classmethod
	def from_wire(cls, wire: Mapping[str, object]) -> SupplierBalanceRequest:
		max_rows = wire["maxRows"]
		if (
			isinstance(max_rows, bool)
			or not isinstance(max_rows, int)
			or not 1 <= max_rows <= _CONTRACT_MAX_ROWS
		):
			raise ValueError(f"SupplierBalanceRequest.maxRows is out of range: {max_rows!r}")
		expires_at = datetime.fromisoformat(_text(wire, "expiresAt"))
		if expires_at.tzinfo is None:
			raise ValueError("SupplierBalanceRequest.expiresAt has no time zone")
		return cls(
			request_ref=_text(wire, "requestRef"),
			requested_at=_text(wire, "requestedAt"),
			expires_at=expires_at,
			currency_code=_text(wire, "currencyCode"),
			max_rows=max_rows,
		)


def amount(value: Decimal) -> str:
	"""ERPNext's own figure as an exact decimal string, without trailing zeros or an exponent."""
	text = format(value, "f")
	return text.rstrip("0").rstrip(".") if "." in text else text


@dataclass(frozen=True)
class OpenDocument:
	source_system: str
	external_id: str
	document_name: str
	outstanding_amount: Decimal

	def to_wire(self) -> dict:
		return {
			"sourceSystem": self.source_system,
			"externalId": self.external_id,
			"documentName": self.document_name,
			"outstandingAmount": amount(self.outstanding_amount),
		}


@dataclass(frozen=True)
class CancelledDocument:
	source_system: str
	external_id: str
	document_name: str

	def to_wire(self) -> dict:
		return {
			"sourceSystem": self.source_system,
			"externalId": self.external_id,
			"documentName": self.document_name,
		}


@dataclass(frozen=True)
class SupplierTotal:
	supplier_ref: str
	ledger_balance: Decimal

	def to_wire(self) -> dict:
		return {"supplierRef": self.supplier_ref, "ledgerBalance": amount(self.ledger_balance)}


@dataclass(frozen=True)
class CompletedSupplierBalanceReport:
	currency_code: str
	read_at: str
	open_documents: tuple[OpenDocument, ...]
	cancelled_documents: tuple[CancelledDocument, ...]
	suppliers: tuple[SupplierTotal, ...]

	def to_wire(self) -> dict:
		return {
			"outcome": "completed",
			"currencyCode": self.currency_code,
			"readAt": self.read_at,
			"openDocuments": [d.to_wire() for d in self.open_documents],
			"cancelledDocuments": [d.to_wire() for d in self.cancelled_documents],
			"suppliers": [s.to_wire() for s in self.suppliers],
		}


@dataclass(frozen=True)
class FailedSupplierBalanceReport:
	failure_code: str
	observed_at: str

	def to_wire(self) -> dict:
		return {"outcome": "failed", "failureCode": self.failure_code, "observedAt": self.observed_at}
