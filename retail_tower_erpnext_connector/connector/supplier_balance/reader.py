# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""Build one supplier balance report from ERPNext's own figures (RTV-42). Pure: ERPNext is behind a port.

The report holds the whole reading or none of it: more rows than ``maxRows`` is ``result_too_large``, and an
ERPNext in another currency than the request's is a failed read, never a converted figure.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

from .contracts import (
	RESULT_TOO_LARGE,
	Books,
	CancelledDocument,
	CompletedSupplierBalanceReport,
	FailedSupplierBalanceReport,
	OpenDocument,
	OpeningDocument,
	SupplierBalanceRequest,
	SupplierTotal,
)


@dataclass(frozen=True)
class RawDocument:
	"""A Purchase Invoice or debit note that carries a Retail Tower key."""

	source_system: str
	external_id: str
	name: str
	outstanding: Decimal
	currency: str  # of the payable account, which is the currency of ``outstanding``


class CurrencyMismatch(Exception):
	"""ERPNext keeps these balances in another currency than the request's."""


class BalanceSource(Protocol):
	"""One consistent snapshot of ERPNext. Every read returns at most ``limit`` rows."""

	def currency(self) -> str: ...

	def open_documents(self, limit: int) -> list[RawDocument]: ...

	def cancelled_documents(self, limit: int) -> list[CancelledDocument]: ...

	def supplier_totals(self, limit: int) -> list[SupplierTotal]: ...

	def books(self, with_checks: bool = False) -> Books:
		"""Whole or an error. Only after :meth:`currency`, which finds the Company."""
		...

	def opening_documents(self, source_system: str) -> tuple[OpeningDocument, ...]:
		"""Whole or an error, on the whole site."""
		...


def build_report(
	source: BalanceSource, request: SupplierBalanceRequest, *, read_at: str
) -> CompletedSupplierBalanceReport | FailedSupplierBalanceReport:
	currency = source.currency()
	if currency != request.currency_code:
		raise CurrencyMismatch(f"ERPNext posts in {currency!r}, the request is in {request.currency_code!r}")
	limit = request.max_rows + 1  # one more than allowed shows that there are too many
	documents = source.open_documents(limit)
	cancelled = source.cancelled_documents(limit)
	totals = source.supplier_totals(limit)
	if len(documents) + len(cancelled) + len(totals) > request.max_rows:
		return FailedSupplierBalanceReport(RESULT_TOO_LARGE, read_at)
	foreign = next((d for d in documents if d.currency != currency), None)
	if foreign is not None:
		raise CurrencyMismatch(f"{foreign.name} is owed in {foreign.currency!r}, not {currency!r}")
	return CompletedSupplierBalanceReport(
		currency_code=currency,
		read_at=read_at,
		open_documents=tuple(
			OpenDocument(d.source_system, d.external_id, d.name, d.outstanding) for d in documents
		),
		cancelled_documents=tuple(cancelled),
		suppliers=tuple(totals),
	)
