# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""Frappe-backed :class:`~.opening_flow.OpeningErpPort` (RT-1703) — ⏳ BENCH-VALIDATION.

The ONLY opening module that imports ``frappe``. A thin adapter: every decision (a refusal, an echo, a race, a
failed Draft, the zero check, a verification failure) lives in the pure ``opening_flow``. It reads and writes the
NATIVE ERPNext v16 documents ERPNext's own opening tools write (Stock Reconciliation "Opening Stock", opening Sales
and Purchase Invoices as the Opening Invoice Creation Tool shapes them, a Journal Entry "Opening Entry") and the
Customer and Supplier masters through the ORM. It never writes the ledger, the Bin or the GL, and never edits or
cancels a document.

Party mirrors: the ERPNext Customer whose ``rt_customer_ref`` is the receivable's ``partyRef`` (unique index),
created in the Selling Settings defaults; the ERPNext Supplier whose ``rt_supplier_ref`` is the payable's
``partyRef`` (the purchase legs' mirror), created with the name only. A party of the same name made by hand is
never adopted (fail closed). An existing mirror is never changed here: the purchase legs own the Supplier's details.

Write identity (RT-1703): every insert and submit runs as the ``RT Opening Writer`` service user
(``opening_writer.py``), so ERPNext's own permission checks apply to it; nothing here passes ``ignore_permissions``.
Reads go through ``frappe.db`` as the poller's user.

Proven by the bench test ``test_opening_db`` in CI.
"""

from __future__ import annotations

import time
from decimal import Decimal

import frappe

from ..limited_sql import limited_sql
from ..schema import index_present
from ..text import scrub
from .frappe_count_port import _reads, classify_submit_failure
from .frappe_exceptions import _dup_provenance_exceptions, _transient_exceptions
from .frappe_refusals import failure_comment
from .index_guard import OPENING_INDEXES
from .opening_flow import (
	JOURNAL_ENTRY,
	PURCHASE_INVOICE,
	SALES_INVOICE,
	START_OF_DAY,
	STOCK_RECONCILIATION,
	AccountFacts,
	ExistingOpening,
	OpeningDuplicateProvenance,
	OpeningRefused,
	OpeningTransient,
	StockRowReadBack,
)
from .opening_writer import as_opening_writer
from .opening_writer import writer_ready as _writer_ready
from .purchase_flow import PurchaseItemFacts
from .warehouse_policy import FrozenWarehouseRejected, assert_postable_warehouse

_LOGGER = "retail_tower_posting"
_SAVEPOINT = "rt_opening_submit"
_PARTIES_SAVEPOINT = "rt_opening_parties"
# For the whole empty-books check. 200,000 stock rows of our own opening took 0.4 s on the practice site.
_BOOKS_CHECK_LIMIT_S = 10
_OUR_OPENING = " or ".join(
	f"""(e.voucher_type = '{doctype}' and exists (
		select 1 from `tab{doctype}` d where d.name = e.voucher_no and d.rt_source_system = %(source)s
			and (d.rt_external_id like 'opening\\_stock:%%' or d.rt_external_id like 'opening\\_ledger:%%')))"""
	for doctype in (STOCK_RECONCILIATION, SALES_INVOICE, PURCHASE_INVOICE, JOURNAL_ENTRY)
)
# By reference, not by status: with the immutable ledger a cancelled opening document keeps live entries.
_FOREIGN_ENTRIES = (
	*(
		f"""select e.voucher_type, e.voucher_no from `tab{ledger}` e
		where e.company = %(company)s and e.is_cancelled = 0 and not ({_OUR_OPENING}) limit 1"""
		for ledger in ("GL Entry", "Stock Ledger Entry")
	),
	# It writes its entries only when it is consolidated.
	"""select 'POS Invoice', name from `tabPOS Invoice`
	where company = %(company)s and docstatus = 1 and ifnull(consolidated_invoice, '') = '' limit 1""",
)
_DEFAULT_SUPPLIER_GROUP = "All Supplier Groups"
_PARTY = {
	SALES_INVOICE: ("customer", "Customer", "rt_customer_ref"),
	PURCHASE_INVOICE: ("supplier", "Supplier", "rt_supplier_ref"),
}
_REF_FIELD = {party: ref_field for _, party, ref_field in _PARTY.values()}

__all__ = ["FrappeOpeningPort"]


def _dec(value) -> Decimal:
	return Decimal(str(value or 0))


class FrappeOpeningPort:
	"""``OpeningErpPort`` over the live site."""

	@_reads
	def indexes_ready(self) -> bool:
		"""Every opening provenance index must exist as the exact unique constraint, or nothing is posted."""
		return all(index_present(dt, name, cols) for dt, name, cols in OPENING_INDEXES)

	@_reads
	def writer_ready(self) -> bool:
		"""The opening write identity exists on the site (the provisioner creates it), or nothing is posted."""
		return _writer_ready()

	@_reads
	def company(self) -> str:
		company = frappe.db.get_single_value("Global Defaults", "default_company")
		if not company:
			raise OpeningRefused("invalid_shape", "the site has no default Company")
		return company

	@_reads
	def company_currency(self, company: str) -> str:
		return frappe.db.get_value("Company", company, "default_currency")

	@_reads
	def amount_precision(self, currency: str) -> int:
		return self._precision("Journal Entry Account", "debit_in_account_currency", currency)

	@_reads
	def rate_precision(self, currency: str) -> int:
		return self._precision("Stock Reconciliation Item", "valuation_rate", currency)

	@_reads
	def quantity_precision(self) -> int:
		return self._precision("Stock Reconciliation Item", "qty", None)

	@_reads
	def line_values(self, lines: list[tuple[str, str]]) -> list[Decimal]:
		"""As ERPNext does it: the Stock Ledger rounds quantity times rate, then the GL Entry rounds that value.
		Neither looks at the currency."""
		ledger = self._precision("Stock Ledger Entry", "stock_value", None)
		gl = int(frappe.get_precision("GL Entry", "debit_in_account_currency"))
		flt = frappe.utils.flt
		return [_dec(flt(flt(flt(qty) * flt(rate), ledger), gl)) for qty, rate in lines]

	def _precision(self, doctype: str, fieldname: str, currency: str | None) -> int:
		from frappe.model.meta import get_field_precision

		return int(get_field_precision(frappe.get_meta(doctype).get_field(fieldname), currency=currency))

	@_reads
	def item_facts(self, item_codes: list[str]) -> dict[str, PurchaseItemFacts]:
		rows = frappe.get_all(
			"Item",
			filters={"name": ["in", item_codes]},
			fields=["name", "stock_uom", "is_stock_item", "has_batch_no", "has_serial_no", "disabled"],
		)
		return {
			r["name"]: PurchaseItemFacts(
				exists=not int(r["disabled"] or 0),
				stock_uom=r["stock_uom"],
				is_stock_item=bool(int(r["is_stock_item"] or 0)),
				has_batch_no=bool(int(r["has_batch_no"] or 0)),
				has_serial_no=bool(int(r["has_serial_no"] or 0)),
			)
			for r in rows
		}

	@_reads
	def warehouse_problem(self, warehouse: str, company: str) -> str | None:
		row = frappe.db.get_value("Warehouse", warehouse, ["company", "is_group", "disabled"], as_dict=True)
		try:
			assert_postable_warehouse(warehouse, row, company)
		except FrozenWarehouseRejected as exc:
			return str(exc)
		if row is not None and int(row.get("disabled") or 0):
			return f"warehouse {warehouse!r} is disabled"
		return None

	def foreign_entry(self, company: str, source_system: str) -> str | None:
		"""In a new snapshot: a transaction that is minutes old would not see what a person has posted since."""
		deadline = time.monotonic() + _BOOKS_CHECK_LIMIT_S
		values = {"company": company, "source": source_system}
		try:
			frappe.db.commit()
			for query in _FOREIGN_ENTRIES:
				for doctype, name in limited_sql(query, values, deadline):
					return f"{doctype} {name}"
		except Exception as exc:  # never a pass
			# "Try later" carries no reason, and Backend-Core gives up after its retry budget: say here why.
			detail = scrub(f"{type(exc).__name__}: {exc}")
			frappe.logger(_LOGGER).error({"event": "posting.opening.books_check_failed", "detail": detail})
			raise OpeningTransient(f"the empty-books check failed: {detail}") from exc
		return None

	@_reads
	def stock_history(self, item_codes: list[str], warehouse: str) -> set[str]:
		"""The Items that already have a live Stock Ledger Entry at ``warehouse``."""
		if not item_codes:
			return set()
		return {
			r["item_code"]
			for r in frappe.get_all(
				"Stock Ledger Entry",
				filters={"item_code": ["in", item_codes], "warehouse": warehouse, "is_cancelled": 0},
				fields=["item_code"],
				group_by="item_code",
			)
		}

	@_reads
	def temporary_opening_account(self, company: str) -> str | None:
		"""The Company's Temporary Opening account, found as the Opening Invoice Creation Tool finds it."""
		names = frappe.get_all(
			"Account",
			filters={"company": company, "account_type": "Temporary", "is_group": 0, "disabled": 0},
			pluck="name",
			order_by="name asc",
		)
		return names[0] if names else None

	@_reads
	def unbilled_receipts_account(self, company: str) -> str | None:
		return frappe.db.get_value("Company", company, "stock_received_but_not_billed") or None

	@_reads
	def invoice_key_ready(self) -> bool:
		return bool(frappe.get_meta("Purchase Invoice").has_field("rt_invoice_external_id"))

	@_reads
	def cost_center(self, company: str) -> str | None:
		return frappe.db.get_value("Company", company, "cost_center") or None

	@_reads
	def account_facts(self, accounts: list[str], company: str) -> dict[str, AccountFacts]:
		if not accounts:
			return {}
		rows = frappe.get_all(
			"Account",
			filters={"name": ["in", accounts], "company": company},
			fields=["name", "is_group", "account_type", "disabled", "report_type", "freeze_account"],
		)
		return {
			r["name"]: AccountFacts(
				exists=True,
				is_group=bool(int(r["is_group"] or 0)),
				account_type=r["account_type"] or "",
				disabled=bool(int(r["disabled"] or 0)),
				profit_and_loss=r["report_type"] == "Profit and Loss",
				frozen=r["freeze_account"] == "Yes" and self._frozen_for_writer(company, r["name"]),
			)
			for r in rows
		}

	def _frozen_for_writer(self, company: str, account: str) -> bool:
		"""ERPNext's own check of a frozen account: a Company may exempt one role from it."""
		from erpnext.accounts.doctype.gl_entry.gl_entry import validate_frozen_account

		with as_opening_writer():
			try:
				validate_frozen_account(company, account)
			except frappe.ValidationError:
				return True
		return False

	@_reads
	def check_posting_date(self, doctype: str, company: str, posting_date: str) -> None:
		"""ERPNext's own checks, as the write identity because a role may be exempt from a closed period."""
		from erpnext.accounts import general_ledger
		from erpnext.accounts.utils import get_fiscal_years

		entry = frappe._dict(posting_date=posting_date, company=company, voucher_type=doctype)
		with as_opening_writer():
			try:
				get_fiscal_years(posting_date, company=company, verbose=0)
				general_ledger.validate_accounting_period([entry])
				general_ledger.check_freezing_date(posting_date, company)
				general_ledger.validate_against_pcv(True, posting_date, company)
			except frappe.ValidationError as exc:
				raise OpeningRefused("closed_period", f"{doctype} of {posting_date}: {exc}") from exc

	@_reads
	def check_bill_numbers(self, company: str, bills: list[tuple[str, str, str]]) -> None:
		"""ERPNext's own optional check: one bill number per Supplier and fiscal year. Compared within the batch
		only. ERPNext's database also ignores accents, so such a pair is still refused later, by ERPNext."""
		if not frappe.db.get_single_value("Accounts Settings", "check_supplier_invoice_uniqueness"):
			return
		from erpnext.accounts.utils import get_fiscal_years

		seen: set[tuple[str, str, str]] = set()
		for supplier_ref, number, posting_date in bills:
			((year, *_),) = get_fiscal_years(posting_date, company=company, verbose=0)
			key = (supplier_ref, number.strip().casefold(), year)
			if key in seen:
				raise OpeningRefused(
					"bill_number_repeated",
					f"bill {number!r} appears twice for one Supplier in {year}, which this site does not allow",
				)
			seen.add(key)

	# -- Party mirrors -----------------------------------------------------------------------------

	def ensure_parties(self, company: str, parties: list[tuple[str, str, str]]) -> list[str]:
		"""As a unit: a party left behind by a refused batch could take the name that the corrected file needs."""
		mirrors: dict[tuple[str, str], str] = {}
		frappe.db.savepoint(_PARTIES_SAVEPOINT)
		try:
			for doctype, party_ref, name in parties:
				if (doctype, party_ref) not in mirrors:
					mirrors[doctype, party_ref] = self._ensure(company, doctype, party_ref, name)
			return [mirrors[doctype, party_ref] for doctype, party_ref, _ in parties]
		except _transient_exceptions() as exc:
			self._rollback(_PARTIES_SAVEPOINT)
			raise OpeningTransient(f"{type(exc).__name__}: {exc}") from exc
		except _dup_provenance_exceptions() as exc:
			# Two workers created the mirror at once (unique party ref): the next tick finds it.
			self._rollback(_PARTIES_SAVEPOINT)
			raise OpeningTransient(f"party mirror race: {exc}") from exc
		except BaseException:
			self._rollback(_PARTIES_SAVEPOINT)
			raise

	def undo_parties(self) -> None:
		"""The first document was refused, so nothing is posted and the new parties go too: a later commit would keep
		them. Only while no document of the ledger exists."""
		self._rollback(_PARTIES_SAVEPOINT)

	def _ensure(self, company: str, doctype: str, party_ref: str, name: str) -> str:
		found = frappe.db.get_value(doctype, {_REF_FIELD[doctype]: party_ref}, "name")
		if found:
			self._check_party(company, doctype, found)
			return found
		if frappe.db.exists(doctype, name) or frappe.db.exists(doctype, {f"{doctype.lower()}_name": name}):
			raise OpeningRefused(
				"party_conflict",
				f"the name {name!r} belongs to another {doctype}, in ERPNext or in this batch; "
				"an operator links or renames one of them",
			)
		build = self._customer_doc if doctype == "Customer" else self._supplier_doc
		with as_opening_writer():
			doc = frappe.get_doc(build(party_ref, name))
			doc.insert()
		return doc.name

	def _check_party(self, company: str, doctype: str, party: str) -> None:
		"""ERPNext's own checks of a party it already has: disabled, frozen, or a Supplier on hold for invoices."""
		from erpnext.accounts.party import validate_party_frozen_disabled

		with as_opening_writer():
			try:
				validate_party_frozen_disabled(company, doctype, party)
			except frappe.ValidationError as exc:
				raise OpeningRefused("party_not_allowed", str(exc)) from exc
		if doctype == "Supplier" and frappe.get_doc(doctype, party).is_blocked_for("Invoices"):
			raise OpeningRefused("party_not_allowed", f"Supplier {party} is on hold for invoices")

	def _customer_doc(self, party_ref: str, name: str) -> dict:
		return {
			"doctype": "Customer",
			"customer_name": name,
			"customer_type": "Company",
			"customer_group": self._leaf("Selling Settings", "customer_group", "Customer Group"),
			"territory": self._leaf("Selling Settings", "territory", "Territory"),
			"rt_customer_ref": party_ref,
		}

	def _leaf(self, settings: str, fieldname: str, tree: str) -> str:
		"""The settings default when it is a leaf, else the first leaf of the tree: ERPNext refuses a Customer in a
		group Customer Group or Territory (bench, RT-1703)."""
		default = frappe.db.get_single_value(settings, fieldname)
		if default and not int(frappe.db.get_value(tree, default, "is_group") or 0):
			return default
		leaf = frappe.db.get_value(tree, {"is_group": 0}, "name", order_by="name asc")
		if not leaf:
			raise OpeningRefused("invalid_shape", f"the site has no non-group {tree} for the Customer mirror")
		return leaf

	def _supplier_doc(self, party_ref: str, name: str) -> dict:
		return {
			"doctype": "Supplier",
			"supplier_name": name,
			"supplier_type": "Company",
			"supplier_group": frappe.db.get_single_value("Buying Settings", "supplier_group")
			or _DEFAULT_SUPPLIER_GROUP,
			"rt_supplier_ref": party_ref,
		}

	# -- Provenance lookup -------------------------------------------------------------------------

	@_reads
	def existing_documents(self, doctype: str, source_system: str, external_id: str) -> list[ExistingOpening]:
		"""Draft, submitted AND cancelled documents carrying the provenance key, with their comparable signature."""
		heads = frappe.get_all(
			doctype,
			filters={"rt_source_system": source_system, "rt_external_id": external_id},
			fields=["name", "docstatus", "posting_date"],
		)
		return [self._existing(doctype, head) for head in heads]

	def _existing(self, doctype: str, head: dict) -> ExistingOpening:
		name = head["name"]
		draft = int(head["docstatus"]) == 0
		posting_time, signature = self._signature(doctype, name)
		return ExistingOpening(
			name=name,
			docstatus=int(head["docstatus"]),
			posting_date=str(head["posting_date"]),
			posting_time=posting_time,
			signature=signature,
			in_flight=draft and bool(frappe.get_doc(doctype, name).is_locked),
			failure=failure_comment(doctype, name) if draft else None,
		)

	def _signature(self, doctype: str, name: str) -> tuple[str, tuple]:
		"""The posting time and the signature shape ``opening_flow`` builds for the same document."""
		if doctype == JOURNAL_ENTRY:
			rows = frappe.get_all(
				"Journal Entry Account",
				filters={"parent": name, "parenttype": JOURNAL_ENTRY},
				fields=["account", "debit_in_account_currency", "credit_in_account_currency"],
				order_by="idx asc",
			)
			return START_OF_DAY, tuple(
				(r["account"], _dec(r["debit_in_account_currency"]), _dec(r["credit_in_account_currency"]))
				for r in rows
			)
		if doctype == STOCK_RECONCILIATION:
			head = frappe.db.get_value(doctype, name, ["posting_time"], as_dict=True)
			rows = frappe.get_all(
				"Stock Reconciliation Item",
				filters={"parent": name},
				fields=["item_code", "warehouse", "qty", "valuation_rate"],
				order_by="idx asc",
			)
			return str(head["posting_time"]), tuple(
				(r["item_code"], r["warehouse"], _dec(r["qty"]), _dec(r["valuation_rate"])) for r in rows
			)
		party_field, party_doctype, ref_field = _PARTY[doctype]
		head = frappe.db.get_value(
			doctype,
			name,
			[party_field, "posting_date", "posting_time", "due_date", "grand_total"],
			as_dict=True,
		)
		party_ref = frappe.db.get_value(party_doctype, head[party_field], ref_field) or ""
		return str(head["posting_time"]), (
			(party_ref, str(head["posting_date"]), str(head["due_date"]), _dec(head["grand_total"])),
		)

	# -- The Temporary Opening ledger ----------------------------------------------------------------

	@_reads
	def balance(self, company: str, account: str) -> Decimal:
		"""Debit minus credit of every live GL Entry on ``account``."""
		return self._net({"company": company, "account": account, "is_cancelled": 0})

	@_reads
	def effect(self, doctype: str, name: str, account: str) -> Decimal:
		"""Debit minus credit that one document posted on ``account``."""
		return self._net({"voucher_type": doctype, "voucher_no": name, "account": account, "is_cancelled": 0})

	def _net(self, filters: dict) -> Decimal:
		entries = frappe.get_all("GL Entry", filters=filters, fields=["debit", "credit"])
		return sum((_dec(e["debit"]) - _dec(e["credit"]) for e in entries), Decimal(0))

	# -- Write and read back -----------------------------------------------------------------------

	def submit(self, payload: dict) -> str:
		"""Insert and submit one document as a unit; any failure rolls it back."""
		frappe.db.savepoint(_SAVEPOINT)
		try:
			payload = self._with_default_uom(payload)
			with as_opening_writer():
				doc = frappe.get_doc(payload)
				doc.insert()
				doc.submit()
			if doc.docstatus != 1:  # ERPNext moved it to a background job: undone, never reported as posted
				raise OpeningRefused("not_submitted", f"ERPNext did not submit the {doc.doctype} at once")
			return doc.name
		except BaseException as exc:
			self._rollback()
			raise self._typed(exc) from exc

	def _with_default_uom(self, payload: dict) -> dict:
		"""An opening invoice row carries the UOM the Opening Invoice Creation Tool gives it: the Stock Settings
		default unit, else ``Nos``."""
		if payload.get("doctype") not in _PARTY:
			return payload
		uom = frappe.db.get_single_value("Stock Settings", "stock_uom") or "Nos"
		return {**payload, "items": [{"uom": uom, **row} for row in payload.get("items", [])]}

	def _rollback(self, save_point: str = _SAVEPOINT) -> None:
		try:
			frappe.db.rollback(save_point=save_point)
		except Exception:
			frappe.db.rollback()  # a deadlock victim loses the savepoint with its transaction

	def _typed(self, exc: BaseException) -> BaseException:
		if isinstance(exc, OpeningRefused):
			return exc
		if isinstance(exc, _transient_exceptions()):
			return OpeningTransient(str(exc))
		if isinstance(exc, _dup_provenance_exceptions()):
			return OpeningDuplicateProvenance(str(exc))
		if isinstance(exc, Exception):
			return classify_submit_failure(exc)
		return exc

	@_reads
	def read_back_stock(self, name: str) -> list[StockRowReadBack]:
		entries = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_type": STOCK_RECONCILIATION, "voucher_no": name, "is_cancelled": 0},
			fields=["item_code", "warehouse", "qty_after_transaction", "valuation_rate"],
		)
		return [
			StockRowReadBack(
				e["item_code"], e["warehouse"], str(e["qty_after_transaction"]), str(e["valuation_rate"])
			)
			for e in entries
		]

	def commit(self) -> None:
		frappe.db.commit()
