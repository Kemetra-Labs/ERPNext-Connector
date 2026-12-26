# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""Frappe-backed :class:`~.purchase_flow.PurchaseErpPort` (RT-1692) — ⏳ BENCH-VALIDATION.

The ONLY purchase module that imports ``frappe``. A thin adapter: every decision (a refusal, an echo, a duplicate,
a failed Draft, a verification failure) lives in the pure ``purchase_flow``. It reads and writes the NATIVE ERPNext
v16 buying documents and the Supplier master through the ORM; it never writes the ledger, the Bin or the GL, never
edits or cancels a buying document, and never sets a valuation rate.

The Supplier mirror (plan section 3.2): the ERPNext Supplier whose ``rt_supplier_ref`` is the Retail Tower
``supplierRef`` (unique index). Missing: created in the Buying Settings default Supplier Group with the Retail Tower
name and tax id. Present: its ``supplier_name`` and ``tax_id`` follow Retail Tower. A Supplier with the same name
made by hand is never adopted (fail closed): linking it is an operator's call.

Proven by the bench test ``test_purchase_receipt_db`` in CI; the behaviours read from the ERPNext v16 source are a
Purchase Receipt row's ``rate`` becoming the Stock Ledger Entry ``incoming_rate`` when the document has no taxes and
no landed cost, and a Draft being locked while it is submitted.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal

import frappe

from ..schema import index_present
from .frappe_count_port import _reads, classify_submit_failure
from .frappe_exceptions import _dup_provenance_exceptions, _transient_exceptions
from .frappe_refusals import failure_comment
from .index_guard import PURCHASE_INDEXES
from .purchase_flow import (
	PURCHASE_RECEIPT,
	ExistingPurchase,
	PurchaseDuplicateProvenance,
	PurchaseItemFacts,
	PurchaseRefused,
	PurchaseRow,
	PurchaseTransient,
	StockLedgerRow,
)
from .purchase_invoice_flow import PURCHASE_INVOICE, InvoiceTotals, ReceiptLine
from .purchase_return_flow import DebitNoteEffect, InvoiceLine, InvoiceReturns
from .supplier_payment_flow import PAYMENT_ENTRY, ExistingPayment, PostedInvoice
from .warehouse_policy import FrozenWarehouseRejected, assert_postable_warehouse

_SAVEPOINT = "rt_purchase_submit"
_ROW_FIELD = "rt_line_ref"
_ITEM_TABLE = {"Purchase Receipt": "Purchase Receipt Item", "Purchase Invoice": "Purchase Invoice Item"}
_ROUNDING_ROW = (
	"Rounding to the supplier's invoice total"  # also finds it on posted invoices: never reword it
)
_DEFAULT_SUPPLIER_GROUP = "All Supplier Groups"
# RT-1688 / RT-1692: the per-tenant VAT switch (the sales template's ``disabled`` flag) and the purchase template.
_SALES_VAT_TEMPLATE = ("Sales Taxes and Charges Template", "RT VAT 14% included")
_PURCHASE_VAT_TEMPLATE = ("Purchase Taxes and Charges Template", "RT VAT 14% purchase")
_PURCHASE_TAX_FIELDS = [
	"charge_type",
	"account_head",
	"rate",
	"included_in_print_rate",
	"add_deduct_tax",
	"category",
	"description",
]

__all__ = ["FrappePurchasePort"]


class FrappePurchasePort:
	"""``PurchaseErpPort`` over the live site."""

	@_reads
	def indexes_ready(self) -> bool:
		"""Every purchase unique index and the row field must exist, or nothing is posted."""
		for doctype, name, columns in PURCHASE_INDEXES:
			if not index_present(doctype, name, columns):
				return False
		return all(frappe.db.has_column(table, _ROW_FIELD) for table in _ITEM_TABLE.values())

	@_reads
	def company(self) -> str:
		company = frappe.db.get_single_value("Global Defaults", "default_company")
		if not company:
			raise PurchaseRefused("invalid_shape", "the site has no default Company")
		return company

	@_reads
	def company_currency(self, company: str) -> str:
		return frappe.db.get_value("Company", company, "default_currency")

	@_reads
	def rate_precision(self, currency: str) -> int:
		"""The decimal places the site keeps for a buying row's ``rate`` in ``currency``."""
		from frappe.model.meta import get_field_precision

		field = frappe.get_meta("Purchase Receipt Item").get_field("rate")
		return int(get_field_precision(field, currency=currency))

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

	# -- Supplier mirror ---------------------------------------------------------------------------

	def ensure_supplier(self, supplier) -> str:
		"""The ERPNext Supplier mirroring ``supplier.supplier_ref``: found and kept current, or created."""
		try:
			return self._ensure_supplier(supplier)
		except _transient_exceptions() as exc:
			raise PurchaseTransient(f"{type(exc).__name__}: {exc}") from exc
		except _dup_provenance_exceptions() as exc:
			# Two workers created the mirror at once (unique rt_supplier_ref): the next tick finds it.
			raise PurchaseTransient(f"supplier mirror race: {exc}") from exc

	def _ensure_supplier(self, supplier) -> str:
		name = frappe.db.get_value("Supplier", {"rt_supplier_ref": supplier.supplier_ref}, "name")
		if name:
			self._refresh_supplier(name, supplier)
			return name
		if frappe.db.exists("Supplier", supplier.name):
			raise PurchaseRefused(
				"supplier_conflict",
				f"a Supplier named {supplier.name!r} exists and is not linked to this Retail Tower supplier; "
				"an operator links or renames it",
			)
		doc = frappe.get_doc(
			{
				"doctype": "Supplier",
				"supplier_name": supplier.name,
				"supplier_group": self._supplier_group(),
				"supplier_type": "Company",
				"tax_id": supplier.tax_registration_number or None,
				"rt_supplier_ref": supplier.supplier_ref,
			}
		)
		doc.insert(ignore_permissions=True)
		return doc.name

	def _refresh_supplier(self, name: str, supplier) -> None:
		current = frappe.db.get_value("Supplier", name, ["supplier_name", "tax_id"], as_dict=True)
		wanted = {"supplier_name": supplier.name, "tax_id": supplier.tax_registration_number or None}
		changed = {k: v for k, v in wanted.items() if (current.get(k) or None) != v}
		if changed:
			doc = frappe.get_doc("Supplier", name)
			doc.update(changed)
			doc.save(ignore_permissions=True)

	def _supplier_group(self) -> str:
		return frappe.db.get_single_value("Buying Settings", "supplier_group") or _DEFAULT_SUPPLIER_GROUP

	# -- Provenance lookup -------------------------------------------------------------------------

	@_reads
	def existing_documents(
		self, doctype: str, source_system: str, external_id: str
	) -> list[ExistingPurchase]:
		"""Draft, submitted AND cancelled documents carrying the provenance key (never submitted only)."""
		heads = frappe.get_all(
			doctype,
			filters={"rt_source_system": source_system, "rt_external_id": external_id},
			fields=["name", "docstatus", "supplier", "posting_date", "posting_time", "return_against"],
		)
		return [self._existing(doctype, head) for head in heads]

	def _existing(self, doctype: str, head: dict) -> ExistingPurchase:
		draft = int(head["docstatus"]) == 0
		rows = frappe.get_all(
			_ITEM_TABLE[doctype],
			filters={"parent": head["name"]},
			fields=["item_code", "qty", "rate", "warehouse"],
			order_by="idx asc",
		)
		return ExistingPurchase(
			name=head["name"],
			docstatus=int(head["docstatus"]),
			supplier=head["supplier"],
			posting_date=str(head["posting_date"]),
			posting_time=str(head["posting_time"]),
			rows=tuple(
				PurchaseRow(r["item_code"], str(r["qty"]), str(r["rate"]), r["warehouse"] or "") for r in rows
			),
			in_flight=draft and bool(frappe.get_doc(doctype, head["name"]).is_locked),
			failure=failure_comment(doctype, head["name"]) if draft else None,
			return_against=head.get("return_against") or None,
		)

	# -- VAT and the receipts an invoice bills -------------------------------------------------------

	@_reads
	def vat_registered(self) -> bool:
		doctype, title = _SALES_VAT_TEMPLATE
		return bool(
			frappe.get_all(doctype, filters={"company": self.company(), "title": title, "disabled": 0})
		)

	@_reads
	def purchase_tax_rows(self) -> tuple[str, list[dict]] | None:
		"""The purchase VAT template and its one row, or ``None`` when it is missing or not as the VAT step made it."""
		doctype, title = _PURCHASE_VAT_TEMPLATE
		names = frappe.get_all(doctype, filters={"company": self.company(), "title": title}, pluck="name")
		if len(names) != 1:
			return None
		rows = frappe.get_all(
			"Purchase Taxes and Charges",
			filters={"parent": names[0], "parenttype": doctype},
			fields=_PURCHASE_TAX_FIELDS,
			order_by="idx asc",
		)
		if len(rows) != 1:
			return None
		row = rows[0]
		shape = (
			row["charge_type"],
			int(row["included_in_print_rate"] or 0),
			row["add_deduct_tax"],
			row["category"],
		)
		if shape != ("On Net Total", 0, "Add", "Total") or float(row["rate"]) != 14:
			return None
		return names[0], [dict(row)]

	@_reads
	def receipt_lines(self, name: str) -> list[ReceiptLine]:
		return [
			ReceiptLine(r["name"], r[_ROW_FIELD] or None, r["item_code"], r["warehouse"] or None)
			for r in frappe.get_all(
				_ITEM_TABLE[PURCHASE_RECEIPT],
				filters={"parent": name},
				fields=["name", "item_code", "warehouse", _ROW_FIELD],
				order_by="idx asc",
			)
		]

	# -- Returns -------------------------------------------------------------------------------------

	@_reads
	def invoice_lines(self, name: str) -> list[InvoiceLine]:
		return [
			InvoiceLine(r["name"], r["pr_detail"] or None)
			for r in frappe.get_all(
				_ITEM_TABLE[PURCHASE_INVOICE],
				filters={"parent": name},
				fields=["name", "pr_detail"],
				order_by="idx asc",
			)
		]

	@_reads
	def return_rows(self, doctype: str, name: str) -> dict[str, str]:
		link = "purchase_receipt_item" if doctype == PURCHASE_RECEIPT else "purchase_invoice_item"
		returned: dict[str, Decimal] = {}
		for r in frappe.get_all(_ITEM_TABLE[doctype], filters={"parent": name}, fields=[link, "qty"]):
			key = r[link] or ""
			returned[key] = returned.get(key, Decimal(0)) - Decimal(
				str(r["qty"])
			)  # a return's qty is negative
		return {row: str(qty) for row, qty in returned.items()}

	@_reads
	def make_return(self, doctype: str, against: str, qty_by_row: dict[str, str], header: dict) -> dict:
		"""ERPNext's own return of ``against`` (rows, rates and taxes mapped by ``make_return_doc``), keeping only
		the returned rows at the returned quantity. Nothing is written here."""
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		link = "purchase_receipt_item" if doctype == PURCHASE_RECEIPT else "purchase_invoice_item"
		doc = make_return_doc(doctype, against)
		kept = []
		for item in doc.items:
			qty = qty_by_row.get(item.get(link))
			if qty is None:
				continue
			returned = -float(qty)
			item.qty = returned
			item.stock_qty = returned * float(item.conversion_factor or 1)
			if doctype == PURCHASE_RECEIPT:
				item.received_qty = returned
				item.rejected_qty = 0
			kept.append(item)
		if len(kept) != len(qty_by_row):
			raise PurchaseRefused(
				"return_not_allowed", f"{against} has no returnable row for every returned line"
			)
		doc.set("items", kept)
		if doctype == PURCHASE_INVOICE:
			doc.update_outstanding_for_self = 0  # RTV-42: off the invoice's balance, not a separate credit
			# ``make_return_doc`` copies the whole rounding cent onto every partial return
			doc.set("taxes", [t for t in doc.taxes if t.description != _ROUNDING_ROW])
		doc.update(header)
		return doc.as_dict()

	@_reads
	def invoice_returns(self, name: str) -> InvoiceReturns:
		notes = frappe.get_all(
			PURCHASE_INVOICE,
			filters={"return_against": name, "is_return": 1, "docstatus": 1},
			fields=["name", "grand_total"],
		)
		returned: dict[str, Decimal] = {}
		for note in notes:
			for row, qty in self.return_rows(PURCHASE_INVOICE, note["name"]).items():
				returned[row] = returned.get(row, Decimal(0)) + Decimal(qty)
		rows = frappe.get_all(
			_ITEM_TABLE[PURCHASE_INVOICE], filters={"parent": name}, fields=["name", "qty", "amount"]
		)
		return InvoiceReturns(
			str(frappe.db.get_value(PURCHASE_INVOICE, name, "grand_total")),
			len(rows),
			{r["name"]: str(r["qty"]) for r in rows if r["amount"]},
			{row: str(qty) for row, qty in returned.items()},
			tuple(str(note["grand_total"]) for note in notes),
		)

	@_reads
	def debit_note_effect(self, name: str) -> DebitNoteEffect:
		entries = frappe.get_all(
			"GL Entry",
			filters={
				"voucher_type": PURCHASE_INVOICE,
				"voucher_no": name,
				"party_type": "Supplier",
				"is_cancelled": 0,
			},
			pluck="against_voucher",
		)
		own = frappe.db.get_value(PURCHASE_INVOICE, name, "update_outstanding_for_self")
		return DebitNoteEffect(bool(int(own or 0)), tuple(sorted({v or "" for v in entries})))

	# -- Supplier payments -----------------------------------------------------------------------------

	@_reads
	def paying_account(self, method: str, company: str) -> str | None:
		"""``cash``: the Company's Mode of Payment ``Cash`` account; ``bank_transfer``: its default bank account."""
		if method == "cash":
			return frappe.db.get_value(
				"Mode of Payment Account", {"parent": "Cash", "company": company}, "default_account"
			)
		return frappe.db.get_value("Company", company, "default_bank_account")

	@_reads
	def payable_account(self, company: str, supplier: str) -> str | None:
		from erpnext.accounts.party import get_party_account

		return get_party_account("Supplier", supplier, company)

	@_reads
	def posted_invoices(self, source_system: str, external_id: str) -> list[PostedInvoice]:
		"""By the document's own key, else by the Retail Tower invoice an opening bill carries (RTV-127). A replaced
		opening leaves its cancelled bill behind: only the live one counts."""
		fields = ["name", "docstatus", "supplier", "outstanding_amount"]
		rows = frappe.get_all(
			PURCHASE_INVOICE,
			filters={"rt_source_system": source_system, "rt_external_id": external_id},
			fields=fields,
		)
		if not rows and external_id.startswith("supplier_invoice:"):
			rows = frappe.get_all(
				PURCHASE_INVOICE,
				filters={"rt_source_system": source_system, "rt_invoice_external_id": external_id},
				fields=fields,
			)
			rows = [r for r in rows if int(r["docstatus"]) != 2] or rows
		return [
			PostedInvoice(r["name"], int(r["docstatus"]), r["supplier"], str(r["outstanding_amount"]))
			for r in rows
		]

	@_reads
	def existing_payments(self, source_system: str, external_id: str) -> list[ExistingPayment]:
		heads = frappe.get_all(
			PAYMENT_ENTRY,
			filters={"rt_source_system": source_system, "rt_external_id": external_id},
			fields=["name", "docstatus", "party", "posting_date", "paid_amount"],
		)
		out = []
		for head in heads:
			draft = int(head["docstatus"]) == 0
			refs = frappe.get_all(
				"Payment Entry Reference",
				filters={"parent": head["name"], "parenttype": PAYMENT_ENTRY},
				fields=["reference_name", "allocated_amount"],
				order_by="idx asc",
			)
			out.append(
				ExistingPayment(
					name=head["name"],
					docstatus=int(head["docstatus"]),
					party=head["party"],
					posting_date=str(head["posting_date"]),
					paid_amount=str(head["paid_amount"]),
					references=tuple((r["reference_name"], str(r["allocated_amount"])) for r in refs),
					in_flight=draft and bool(frappe.get_doc(PAYMENT_ENTRY, head["name"]).is_locked),
					failure=failure_comment(PAYMENT_ENTRY, head["name"]) if draft else None,
				)
			)
		return out

	@_reads
	def supplier_debit(self, name: str) -> str:
		entries = frappe.get_all(
			"GL Entry",
			filters={
				"voucher_type": PAYMENT_ENTRY,
				"voucher_no": name,
				"party_type": "Supplier",
				"is_cancelled": 0,
			},
			fields=["credit", "debit"],
		)
		return str(sum((Decimal(str(e["debit"])) - Decimal(str(e["credit"])) for e in entries), Decimal(0)))

	# -- Write and read back -----------------------------------------------------------------------

	def submit(self, payload: dict) -> str:
		"""Insert and submit one document as a unit; any failure rolls it back.

		No total is read: a Payment Entry has no ``grand_total``."""
		return self.submit_checked(payload, None)

	def submit_checked(self, payload: dict, check, settle_to: str | None = None) -> str:
		"""Insert the Draft, let ``check`` (when given) judge ERPNext's own grand total, bring it to exactly
		``settle_to`` (when given) with a rounding row, then submit; any failure rolls back."""
		return self._submit(payload, check, None if settle_to is None else lambda _total: settle_to)

	def submit_debit_note(self, payload: dict, settle: Callable[[str], str | None]) -> str:
		return self._submit(payload, None, settle)

	def _submit(self, payload: dict, check, settle: Callable[[str], str | None] | None) -> str:
		frappe.db.savepoint(_SAVEPOINT)
		try:
			doc = frappe.get_doc(payload)
			doc.insert()
			problem = check(str(doc.grand_total)) if check is not None else None
			settle_to = settle(str(doc.grand_total)) if settle is not None and not problem else None
			if settle_to is not None:
				problem = self._settle(doc, Decimal(settle_to))
			if not problem:
				if payload.get("update_outstanding_for_self") == 0:
					# While inserting, ERPNext compares the debit note's total from BEFORE it is recalculated with the
					# invoice's balance and may turn this back to 1. The totals are final now: let submit decide.
					doc.update_outstanding_for_self = 0
				doc.submit()
				return doc.name
		except BaseException as exc:
			self._rollback()
			raise self._typed(exc) from exc
		self._rollback()  # the Draft is never left behind: nothing was posted
		raise PurchaseRefused("total_mismatch", problem)

	def _settle(self, doc, target: Decimal) -> str | None:
		"""Owner decision 2026-12-03 (option A, accountant sign-off pending): the invoice owes the supplier's stated
		total. ERPNext's rounding difference (already within the tolerance) becomes one Actual row on the Company's
		Round Off account, as ERPNext itself books rounding."""
		difference = target - Decimal(str(doc.grand_total))
		if difference == 0:
			return None
		account, cost_center = frappe.get_cached_value(
			"Company", doc.company, ["round_off_account", "round_off_cost_center"]
		)
		if not account:
			raise PurchaseRefused("unmapped_bucket", f"Company {doc.company!r} has no Round Off account")
		doc.append(
			"taxes",
			{
				"charge_type": "Actual",
				"category": "Total",
				"add_deduct_tax": "Add" if difference > 0 else "Deduct",
				"account_head": account,
				"cost_center": cost_center,
				"description": _ROUNDING_ROW,
				"tax_amount": float(abs(difference)),
			},
		)
		doc.save()
		if Decimal(str(doc.grand_total)) != target:
			return f"the grand total is {doc.grand_total} after rounding, the supplier total is {target}"
		return None

	@_reads
	def invoice_totals(self, name: str) -> InvoiceTotals:
		grand_total = frappe.db.get_value(PURCHASE_INVOICE, name, "grand_total")
		entries = frappe.get_all(
			"GL Entry",
			filters={
				"voucher_type": PURCHASE_INVOICE,
				"voucher_no": name,
				"party_type": "Supplier",
				"is_cancelled": 0,
			},
			fields=["credit", "debit"],
		)
		payable = sum((Decimal(str(e["credit"])) - Decimal(str(e["debit"])) for e in entries), Decimal(0))
		return InvoiceTotals(str(grand_total), str(payable))

	def _rollback(self) -> None:
		try:
			frappe.db.rollback(save_point=_SAVEPOINT)
		except Exception:
			frappe.db.rollback()  # a deadlock victim loses the savepoint with its transaction

	def _typed(self, exc: BaseException) -> BaseException:
		if isinstance(exc, PurchaseRefused):
			return exc  # already typed (a refusal raised while the Draft was being settled)
		if isinstance(exc, _transient_exceptions()):
			return PurchaseTransient(str(exc))
		if isinstance(exc, _dup_provenance_exceptions()):
			return PurchaseDuplicateProvenance(str(exc))
		if isinstance(exc, Exception):
			return classify_submit_failure(exc)
		return exc

	@_reads
	def read_back(self, doctype: str, name: str) -> list[StockLedgerRow]:
		"""The document's live Stock Ledger Entries with their incoming rate."""
		entries = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_type": doctype, "voucher_no": name, "is_cancelled": 0},
			fields=["item_code", "warehouse", "actual_qty", "incoming_rate"],
		)
		return [
			StockLedgerRow(e["item_code"], e["warehouse"], str(e["actual_qty"]), str(e["incoming_rate"]))
			for e in entries
		]

	def commit(self) -> None:
		frappe.db.commit()
