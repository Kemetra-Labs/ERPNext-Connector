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

Asked for the books too (RTV-88), it also reads, after the balances and under one time limit:

* whether the Company has a live ``GL Entry``, a live ``Stock Ledger Entry`` (goods at zero cost move stock without
  a ledger entry), or a submitted ``POS Invoice`` that is not consolidated (it writes its entries later);
* the fiscal years ERPNext accepts for the Company, by the rule of ERPNext's own ``get_fiscal_years`` but not from
  its cache: not disabled, and either for every company or listing this one;
* when asked (RTV-92), whether the site uses ERPNext's immutable ledger, not from the cache either.

Asked for the opening documents (RTV-90), it finds every live document and draft that carries an opening reference
of the named source, in every Company because the references are unique on the site. Never a party name or an amount.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from decimal import Decimal

import frappe

from ..limited_sql import limited_sql
from .contracts import MAX_OPENING_DOCUMENTS, Books, CancelledDocument, OpeningDocument, SupplierTotal
from .reader import RawDocument

_UUID = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_KEY = f"^(supplier_invoice|supplier_return):{_UUID}$"
_REF = f"^{_UUID}$"
# For all the books queries together, because a person may be waiting: MariaDB ends a slower query with an error.
# `Stock Ledger Entry` has no index on the company, so a large ledger with no live row of this Company is read whole.
_BOOKS_LIMIT_S = 5
_OPENING_LIMIT_S = 5
_OPENING_DOCTYPES = ("Stock Reconciliation", "Sales Invoice", "Purchase Invoice", "Journal Entry")
_LIVE_ENTRIES = (
	"select 1 from `tabGL Entry` where company = %(company)s and is_cancelled = 0 limit 1",
	"select 1 from `tabStock Ledger Entry` where company = %(company)s and is_cancelled = 0 limit 1",
	"""select 1 from `tabPOS Invoice`
	where company = %(company)s and docstatus = 1 and ifnull(consolidated_invoice, '') = '' limit 1""",
)


class TooManyOpeningDocuments(Exception):
	"""More than the contract takes. The list is never sent in part."""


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
		currency = frappe.db.get_value("Company", company, "default_currency")
		if not currency:
			raise ValueError("the default Company does not exist or has no currency")
		self._company = company
		return currency

	def open_documents(self, limit: int) -> list[RawDocument]:
		# RTV-127: an opening bill is reported under the Retail Tower invoice it is what is left of.
		rows = frappe.db.sql(
			"""
			select rt_source_system, coalesce(nullif(rt_invoice_external_id, ''), rt_external_id) as document_key,
				name, cast(outstanding_amount as char), party_account_currency
			from `tabPurchase Invoice`
			where company = %(company)s and docstatus = 1 and outstanding_amount != 0
				and (rt_external_id regexp %(key)s or rt_invoice_external_id regexp %(key)s)
				and rt_source_system != ''
			order by name limit %(limit)s
			""",
			{"company": self._company, "key": _KEY, "limit": limit},
		)
		return [RawDocument(r[0], r[1], r[2], Decimal(r[3]), r[4]) for r in rows]

	def cancelled_documents(self, limit: int) -> list[CancelledDocument]:
		# A replaced opening leaves its cancelled bill behind: the invoice is cancelled only when no bill of it is live.
		rows = frappe.db.sql(
			"""
			select c.rt_source_system, coalesce(nullif(c.rt_invoice_external_id, ''), c.rt_external_id), c.name
			from `tabPurchase Invoice` c
			where c.company = %(company)s and c.docstatus = 2
				and (c.rt_external_id regexp %(key)s or c.rt_invoice_external_id regexp %(key)s)
				and c.rt_source_system != ''
				and not exists (
					select 1 from `tabPurchase Invoice` l
					where l.company = c.company and l.docstatus = 1
						and nullif(c.rt_invoice_external_id, '') = l.rt_invoice_external_id
				)
			order by c.name limit %(limit)s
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

	def books(self, with_checks: bool = False) -> Books:
		if self._company is None:
			raise ValueError("the site has no default Company")
		deadline = time.monotonic() + _BOOKS_LIMIT_S
		has_history = any(self._limited(query, deadline) for query in _LIVE_ENTRIES)
		years = self._limited(
			"""
			select y.year_start_date, y.year_end_date
			from `tabFiscal Year` y
			where y.disabled = 0 and (
				not exists (select 1 from `tabFiscal Year Company` c where c.parent = y.name)
				or exists (
					select 1 from `tabFiscal Year Company` c where c.parent = y.name and c.company = %(company)s
				)
			)
			order by y.year_start_date desc
			""",
			deadline,
		)
		immutable = (
			bool(frappe.db.get_single_value("Accounts Settings", "enable_immutable_ledger", cache=False))
			if with_checks
			else None
		)
		return Books(has_history, tuple((start, end) for start, end in years), immutable)

	def opening_documents(self, source_system: str) -> tuple[OpeningDocument, ...]:
		deadline = time.monotonic() + _OPENING_LIMIT_S
		found: list[OpeningDocument] = []
		for doctype in _OPENING_DOCTYPES:
			# By the unique key (source, reference). A backslash keeps `_` from matching any character.
			rows = self._limited(
				f"""
				select rt_external_id, name, docstatus from `tab{doctype}`
				where rt_source_system = %(source)s and docstatus < 2
					and (rt_external_id like 'opening\\_stock:%%' or rt_external_id like 'opening\\_ledger:%%')
				order by rt_external_id limit {MAX_OPENING_DOCUMENTS + 1}
				""",
				deadline,
				source=source_system,
			)
			if len(found) + len(rows) > MAX_OPENING_DOCUMENTS:
				raise TooManyOpeningDocuments(f"more than {MAX_OPENING_DOCUMENTS} opening documents")
			busy = self._busy(doctype, [name for _, name, status in rows if status == 0], deadline)
			found += [
				OpeningDocument(
					key,
					doctype,
					name,
					"submitted" if status == 1 else "in_progress" if name in busy else "draft",
				)
				for key, name, status in rows
			]
		return tuple(found)

	def _busy(self, doctype: str, drafts: list[str], deadline: float) -> set[str]:
		"""The drafts ERPNext still works on: locked by a background job, or waiting in the Submission Queue."""
		if not drafts:
			return set()
		queued = self._limited(
			"""select ref_docname from `tabSubmission Queue`
			where ref_doctype = %(doctype)s and ref_docname in %(drafts)s and status = 'Queued'""",
			deadline,
			doctype=doctype,
			drafts=drafts,
		)
		locked = {name for name in drafts if frappe.get_doc({"doctype": doctype, "name": name}).is_locked}
		return locked | {row[0] for row in queued}

	def _limited(self, query: str, deadline: float, **values) -> list:
		return limited_sql(query, {"company": self._company, **values}, deadline)
