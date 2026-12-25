# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""Wire shapes of Backend-Core's supplier balance feed (``supplier-balance-feed.yaml`` 1.3.0-draft, RTV-42, RTV-88,
RTV-90, RTV-92).

Class names are the contract's schema names. The feed item is parsed tolerantly (an additive field never stops
a reading); what the Connector sends is built here, exactly as the strict report schema wants it. NO frappe.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

RESULT_TOO_LARGE = "result_too_large"
READ_FAILED = "read_failed"
_CONTRACT_MAX_ROWS = 10000
_CONTRACT_MAX_FISCAL_YEARS = 100
MAX_OPENING_DOCUMENTS = 5000
# The contract's own pattern, as one literal so that the contracts check can compare the two.
_OPENING_KEY = re.compile(
	r"^(opening_stock:[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
	r"|opening_ledger:[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
	r"#(receivable:[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
	r"|payable:[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}|journal))\Z"
)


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
	include_books: bool = False
	include_books_checks: bool = False  # only with ``include_books`` (RTV-92)
	opening_source_system: str | None = None  # whose opening documents are wanted (RTV-90)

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
		opening_source = wire.get("openingSourceSystem")
		return cls(
			request_ref=_text(wire, "requestRef"),
			requested_at=_text(wire, "requestedAt"),
			expires_at=expires_at,
			currency_code=_text(wire, "currencyCode"),
			max_rows=max_rows,
			include_books=wire.get("includeBooks") is True,
			include_books_checks=wire.get("includeBooksChecks") is True,
			opening_source_system=opening_source
			if isinstance(opening_source, str) and opening_source
			else None,
		)


def amount(value: Decimal) -> str:
	"""ERPNext's own figure as an exact decimal string, without trailing zeros or an exponent."""
	text = format(value, "f")
	return text.rstrip("0").rstrip(".") if "." in text else text


@dataclass(frozen=True)
class Books:
	"""Whether the Company already has live entries, and the fiscal years ERPNext accepts for it (RTV-88)."""

	has_history: bool
	fiscal_years: tuple[tuple[date, date], ...]  # first and last day, newest first
	# RTV-92, only when asked: an older Backend-Core refuses a field it does not know.
	immutable_ledger: bool | None = None

	def __post_init__(self) -> None:
		if not isinstance(self.has_history, bool):
			raise ValueError("Books.has_history must be a bool")
		if any(type(day) is not date for year in self.fiscal_years for day in year):
			raise ValueError("Books.fiscal_years must hold dates")

	def to_wire(self) -> dict:
		wire: dict = {
			"history": "present" if self.has_history else "none",
			"fiscalYears": [
				{"startDate": start.isoformat(), "endDate": end.isoformat()}
				for start, end in self.fiscal_years[:_CONTRACT_MAX_FISCAL_YEARS]
			],
		}
		if self.immutable_ledger is not None:
			# `emptyBooksCheck`: this Connector takes `requireEmptyBooks` in an opening body (posting/opening_flow.py).
			wire.update(immutableLedger=self.immutable_ledger, emptyBooksCheck=True)
		return wire


@dataclass(frozen=True)
class OpeningDocument:
	"""A document in ERPNext that carries an opening reference of Retail Tower and is not cancelled (RTV-90)."""

	external_id: str
	doctype: str
	name: str
	state: str  # submitted | draft | in_progress

	def __post_init__(self) -> None:
		if not _OPENING_KEY.fullmatch(self.external_id):
			raise ValueError(f"{self.doctype} {self.name} carries an unknown opening reference")

	def to_wire(self) -> dict:
		return {
			"externalId": self.external_id,
			"doctype": self.doctype,
			"name": self.name,
			"state": self.state,
		}


def _extra_parts(books: Books | None, opening_documents: tuple[OpeningDocument, ...] | None) -> dict:
	"""What was asked for beside the balances. An absent key means unknown; an empty list means nothing was found."""
	parts: dict = {} if books is None else {"books": books.to_wire()}
	if opening_documents is not None:
		parts["openingDocuments"] = [d.to_wire() for d in opening_documents]
	return parts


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
	books: Books | None = None
	opening_documents: tuple[OpeningDocument, ...] | None = None

	def to_wire(self) -> dict:
		return {
			"outcome": "completed",
			"currencyCode": self.currency_code,
			"readAt": self.read_at,
			"openDocuments": [d.to_wire() for d in self.open_documents],
			"cancelledDocuments": [d.to_wire() for d in self.cancelled_documents],
			"suppliers": [s.to_wire() for s in self.suppliers],
			**_extra_parts(self.books, self.opening_documents),
		}


@dataclass(frozen=True)
class FailedSupplierBalanceReport:
	failure_code: str
	observed_at: str
	books: Books | None = None
	opening_documents: tuple[OpeningDocument, ...] | None = None

	def to_wire(self) -> dict:
		return {
			"outcome": "failed",
			"failureCode": self.failure_code,
			"observedAt": self.observed_at,
			**_extra_parts(self.books, self.opening_documents),
		}
