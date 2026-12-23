# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""Frappe glue of the supplier balance reader (RTV-42): BENCH-VALIDATION. Reads only, never writes.

ONE SNAPSHOT. :meth:`FrappeBalanceSource.open_snapshot` commits, which ends the job's transaction; the next read
opens a new one, and under InnoDB's REPEATABLE READ (Frappe's default) every later read of the report sees that
same instant. So a document committed before the request was made is always in the reading. The three lists are
plain SQL (never ``frappe.get_cached_value`` or the ORM's caches), and the sums stay in SQL, cast to text: the
MariaDB driver would turn a ``decimal`` into a float.

What is read, for the site's default Company:

* ``Purchase Invoice`` rows (a debit note is one too) whose ``rt_external_id`` is a ``supplier_invoice:`` or
  ``supplier_return:`` key, submitted with an ``outstanding_amount`` or cancelled;
* ``Payment Ledger Entry``: ``sum(amount)`` for each Supplier mirrored from Retail Tower, payable accounts,
  not delinked. ``amount`` is in the company currency.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import frappe

from .contracts import CancelledDocument, SupplierTotal
from .reader import RawDocument

_UUID = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_KEY = f"^(supplier_invoice|supplier_return):{_UUID}$"
_REF = f"^{_UUID}$"


def utc_now() -> datetime:
	return datetime.now(UTC)


class FrappeBalanceSource:
	"""``BalanceSource`` over the live site."""

	def __init__(self) -> None:
		self._company: str | None = None

	def open_snapshot(self) -> None:
		frappe.db.commit()

	def close_snapshot(self) -> None:
		"""End the read transaction before the report is sent, so no old snapshot stays open meanwhile."""
		frappe.db.rollback()

	def currency(self) -> str:
		company = frappe.db.get_single_value("Global Defaults", "default_company", cache=False)
		if not company:
			raise ValueError("the site has no default Company")
		self._company = company
		return frappe.db.get_value("Company", company, "default_currency")

	def open_documents(self, limit: int) -> list[RawDocument]:
		rows = frappe.db.sql(
			"""
			select rt_source_system, rt_external_id, name, cast(outstanding_amount as char), party_account_currency
			from `tabPurchase Invoice`
			where company = %(company)s and docstatus = 1 and outstanding_amount != 0
				and rt_external_id regexp %(key)s and rt_source_system != ''
			order by name limit %(limit)s
			""",
			{"company": self._company, "key": _KEY, "limit": limit},
		)
		return [RawDocument(r[0], r[1], r[2], Decimal(r[3]), r[4]) for r in rows]

	def cancelled_documents(self, limit: int) -> list[CancelledDocument]:
		rows = frappe.db.sql(
			"""
			select rt_source_system, rt_external_id, name
			from `tabPurchase Invoice`
			where company = %(company)s and docstatus = 2
				and rt_external_id regexp %(key)s and rt_source_system != ''
			order by name limit %(limit)s
			""",
			{"company": self._company, "key": _KEY, "limit": limit},
		)
		return [CancelledDocument(*r) for r in rows]

	def supplier_totals(self, limit: int) -> list[SupplierTotal]:
		rows = frappe.db.sql(
			"""
			select s.rt_supplier_ref, cast(sum(p.amount) as char)
			from `tabPayment Ledger Entry` p
			join `tabSupplier` s on s.name = p.party
			where p.company = %(company)s and p.party_type = 'Supplier' and p.account_type = 'Payable'
				and p.delinked = 0 and s.rt_supplier_ref regexp %(ref)s
			group by s.name, s.rt_supplier_ref
			having sum(p.amount) != 0
			order by s.name limit %(limit)s
			""",
			{"company": self._company, "ref": _REF, "limit": limit},
		)
		return [SupplierTotal(r[0], Decimal(r[1])) for r in rows]
