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

from decimal import Decimal

import frappe

from ..schema import index_present
from .frappe_count_port import _reads, classify_submit_failure
from .frappe_exceptions import _dup_provenance_exceptions, _transient_exceptions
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

_SAVEPOINT = "rt_opening_submit"
_CLOSED_MARKERS = (
	"books have been closed",
	"accounting period",
	"not in any active fiscal year",
	"fiscal year",
)
_DEFAULT_SUPPLIER_GROUP = "All Supplier Groups"
_PARTY = {
	SALES_INVOICE: ("customer", "Customer", "rt_customer_ref"),
	PURCHASE_INVOICE: ("supplier", "Supplier", "rt_supplier_ref"),
}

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

	def _precision(self, doctype: str, fieldname: str, currency: str) -> int:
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
	def cost_center(self, company: str) -> str | None:
		return frappe.db.get_value("Company", company, "cost_center") or None

	@_reads
	def account_facts(self, accounts: list[str], company: str) -> dict[str, AccountFacts]:
		if not accounts:
			return {}
		rows = frappe.get_all(
			"Account",
			filters={"name": ["in", accounts], "company": company},
			fields=["name", "is_group", "account_type", "disabled"],
		)
		return {
			r["name"]: AccountFacts(
				exists=True,
				is_group=bool(int(r["is_group"] or 0)),
				account_type=r["account_type"] or "",
				disabled=bool(int(r["disabled"] or 0)),
			)
			for r in rows
		}

	# -- Party mirrors -----------------------------------------------------------------------------

	def ensure_customer(self, party_ref: str, name: str) -> str:
		return self._guarded(
			lambda: self._ensure("Customer", "rt_customer_ref", party_ref, name, self._customer_doc)
		)

	def ensure_supplier(self, party_ref: str, name: str) -> str:
		return self._guarded(
			lambda: self._ensure("Supplier", "rt_supplier_ref", party_ref, name, self._supplier_doc)
		)

	def _guarded(self, call) -> str:
		try:
			return call()
		except _transient_exceptions() as exc:
			raise OpeningTransient(f"{type(exc).__name__}: {exc}") from exc
		except _dup_provenance_exceptions() as exc:
			# Two workers created the mirror at once (unique party ref): the next tick finds it.
			raise OpeningTransient(f"party mirror race: {exc}") from exc

	def _ensure(self, doctype: str, ref_field: str, party_ref: str, name: str, build) -> str:
		found = frappe.db.get_value(doctype, {ref_field: party_ref}, "name")
		if found:
			return found
		name_field = "customer_name" if doctype == "Customer" else "supplier_name"
		if frappe.db.exists(doctype, name) or frappe.db.exists(doctype, {name_field: name}):
			raise OpeningRefused(
				"party_conflict",
				f"a {doctype} named {name!r} exists and is not linked to this Retail Tower party; "
				"an operator links or renames it",
			)
		with as_opening_writer():
			doc = frappe.get_doc(build(party_ref, name))
			doc.insert()
		return doc.name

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
			failure=self._failure_comment(doctype, name) if draft else None,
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

	def _failure_comment(self, doctype: str, name: str) -> str | None:
		rows = frappe.get_all(
			"Comment",
			filters={
				"reference_doctype": doctype,
				"reference_name": name,
				"content": ["like", "%Action Failed%"],
			},
			fields=["content"],
			order_by="creation desc",
			limit=1,
		)
		return rows[0]["content"] if rows else None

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

	def _rollback(self) -> None:
		try:
			frappe.db.rollback(save_point=_SAVEPOINT)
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
			text = f"{type(exc).__name__}: {exc}"
			if any(marker in text.lower() for marker in _CLOSED_MARKERS):
				return OpeningRefused("closed_period", text)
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
