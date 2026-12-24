# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""The ``supplier_payment`` leg (RT-1692, W10 I-10c; posting feed 1.22.0-draft): one payment to a supplier as one
submitted ERPNext Payment Entry (``Pay``), exactly once, verified, never faked.

Pure orchestration over an injected :class:`SupplierPaymentPort` (``frappe_purchase_port`` in production). What it
guarantees (plan Confluence page 105381890; posting feed 1.22.0-draft):

  - ``cash`` pays from the Company's Mode of Payment ``Cash`` account, ``bank_transfer`` from the Company's default
    bank account; a Company without that account refuses the payment (an operator sets it);
  - each allocation pays a supplier invoice the Connector posted, found by its provenance key: one not posted yet is
    ``failed_transient`` (Backend-Core re-offers the payment); one cancelled, of another supplier, or with less
    outstanding than the allocation refuses the WHOLE payment before anything is written;
  - each credit (RTV-42) uses what is left of an earlier return's debit note, found by its provenance key, as one
    NEGATIVE row of the same Payment Entry. ERPNext accepts rows that do not add up to the amount, so the sum is
    checked when the work item is parsed; a debit note that is cancelled, of another supplier or without enough
    credit left refuses the whole payment (``credit_not_available``), and one not posted yet is transient;
  - the posting date is the work item's ``businessDate`` (a Payment Entry has no posting time);
  - exactly once by the provenance key, across Draft, submitted and cancelled documents. The key is looked up before
    anything can refuse the payment: a refusal tells Backend-Core that the debt is payable again, so a payment that
    exists, or whose lookup failed, is never refused;
  - after the write the Supplier's ledger is debited with exactly the amount. A mismatch on a persisted document is
    ``reconciliation_required``, never a false ``posted``.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

from .contracts import ErpnextDocumentRef, PostingWorkItem, SupplierPaymentPosting
from .idempotency import IdempotencyStore
from .purchase_flow import (
	PurchaseDuplicateProvenance,
	PurchaseErpPort,
	PurchaseRefused,
	PurchaseTransient,
	_refuse,
	posting_stamp,
)
from .purchase_invoice_flow import PURCHASE_INVOICE
from .transfer_flow import _Acker, _record
from .uom import UomMap

PAYMENT_ENTRY = "Payment Entry"


@dataclass(frozen=True)
class ExistingPayment:
	"""One Payment Entry found by provenance (Draft, submitted or cancelled)."""

	name: str
	docstatus: int
	party: str
	posting_date: str
	paid_amount: str
	references: tuple[
		tuple[str, str], ...
	]  # (Purchase Invoice name, allocated amount; negative: credit used)
	in_flight: bool = False
	failure: str | None = None


@dataclass(frozen=True)
class PostedInvoice:
	"""A Purchase Invoice or debit note found by provenance, with what is outstanding (credit left: negative)."""

	name: str
	docstatus: int
	supplier: str
	outstanding: str


class SupplierPaymentPort(PurchaseErpPort, Protocol):
	"""The purchase port plus what a payment needs."""

	def paying_account(self, method: str, company: str) -> str | None: ...

	def payable_account(self, company: str, supplier: str) -> str | None: ...

	def posted_invoices(self, source_system: str, external_id: str) -> list[PostedInvoice]: ...

	def existing_payments(self, source_system: str, external_id: str) -> list[ExistingPayment]: ...

	def supplier_debit(self, name: str) -> str: ...


@dataclass(frozen=True)
class _Decision:
	action: str  # proceed | echo | in_flight | reconcile
	document: ExistingPayment | None = None
	message: str = ""


# ---------------------------------------------------------------------------------------------
# Pure rules
# ---------------------------------------------------------------------------------------------


def payment_shape_problem(work_item: PostingWorkItem, body: SupplierPaymentPosting) -> str | None:
	expected = f"supplier_payment:{body.payment_ref}"
	if work_item.external_id.lower() != expected.lower():
		return f"externalId {work_item.external_id!r} is not the provenance key {expected!r}"
	return None


def _refs_key(refs) -> list[tuple[str, Decimal]]:
	return sorted((name, Decimal(amount)) for name, amount in refs)


def payment_mismatch(
	doc: ExistingPayment, supplier: str, posting_date: str, amount: str, refs: tuple[tuple[str, str], ...]
) -> str | None:
	if doc.posting_date != posting_date:
		return f"{doc.name} is dated {doc.posting_date}, not {posting_date}"
	if doc.party != supplier:
		return f"{doc.name} pays {doc.party!r}, the intent pays {supplier!r}"
	if Decimal(doc.paid_amount) != Decimal(amount):
		return f"{doc.name} pays {doc.paid_amount}, the intent pays {amount}"
	if _refs_key(doc.references) != _refs_key(refs):
		return f"{doc.name} allocations differ from the intent"
	return None


def classify_payment(
	docs: list[ExistingPayment],
	supplier: str,
	posting_date: str,
	amount: str,
	refs: tuple[tuple[str, str], ...],
) -> _Decision:
	"""Draft-aware, fail-closed, as the other purchase legs."""
	if not docs:
		return _Decision("proceed")
	submitted = [d for d in docs if d.docstatus == 1]
	if len(submitted) > 1:
		return _Decision("reconcile", submitted[0], f"{len(submitted)} submitted payments carry this key")
	if submitted:
		doc = submitted[0]
		why = payment_mismatch(doc, supplier, posting_date, amount, refs)
		return _Decision("reconcile", doc, why) if why else _Decision("echo", doc)
	if len(docs) > 1:
		return _Decision("reconcile", docs[0], f"{len(docs)} payments carry this key")
	doc = docs[0]
	if doc.docstatus == 2:
		return _Decision(
			"reconcile", doc, f"{doc.name} is cancelled; the outcome is unknown, never re-posted"
		)
	if doc.in_flight:
		return _Decision("in_flight", doc)
	reason = f": {doc.failure}" if doc.failure else ""
	return _Decision(
		"reconcile", doc, f"{doc.name} is a Draft that is not in flight and did not submit{reason}"
	)


def build_payment(
	body: SupplierPaymentPosting,
	*,
	company: str,
	supplier: str,
	posting_date: str,
	accounts: tuple[str, str],
	provenance: tuple[str, str],
	refs: tuple[tuple[str, str], ...],
) -> dict:
	paid_from, paid_to = accounts
	# Numbers, not strings: ERPNext's Payment Entry sums the allocations itself (``0 + "100.00"`` raises), unlike
	# the buying documents, whose controllers ``flt`` every amount. The intent's decimal strings convert exactly to
	# the float Frappe keeps for a Currency field.
	amount = float(Decimal(body.amount))
	return {
		"doctype": PAYMENT_ENTRY,
		"payment_type": "Pay",
		"company": company,
		"posting_date": posting_date,
		"party_type": "Supplier",
		"party": supplier,
		"paid_from": paid_from,
		"paid_to": paid_to,
		"paid_from_account_currency": body.currency_code,
		"paid_to_account_currency": body.currency_code,
		"paid_amount": amount,
		"received_amount": amount,
		"source_exchange_rate": 1,
		"target_exchange_rate": 1,
		"reference_no": body.reference or body.payment_ref,
		"reference_date": posting_date,
		"rt_source_system": provenance[0],
		"rt_external_id": provenance[1],
		"references": [
			{
				"reference_doctype": PURCHASE_INVOICE,
				"reference_name": name,
				"allocated_amount": float(Decimal(allocated)),
			}
			for name, allocated in refs
		],
	}


# ---------------------------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------------------------


def post_payment(
	work_item: PostingWorkItem,
	acker: _Acker,
	store: IdempotencyStore,
	port: SupplierPaymentPort,
	env: tuple[str, UomMap],
) -> str:
	body = work_item.supplier_payment
	assert body is not None  # parse guarantees the kind's own body
	# Until the lookup has answered, and once it has found a document, nothing below may end in a refusal: every
	# way out is a posted, reconciled or transient ack, also when sending that ack fails.
	existing = _lookup(work_item, port)
	if existing:
		return _settle(work_item, acker, store, port, env[0], existing)
	intent = _resolve(work_item, body, port, env[0], check_outstanding=True)
	payload = build_payment(
		body,
		company=intent.company,
		supplier=intent.supplier,
		posting_date=intent.posting_date,
		accounts=_accounts(body, port, intent.company, intent.supplier),
		provenance=(work_item.source_system, work_item.external_id),
		refs=intent.refs,
	)
	try:
		name = port.submit(payload)
	except PurchaseDuplicateProvenance:
		existing = _lookup(work_item, port)
		if not existing:
			raise PurchaseTransient("the key is taken, but its document is not visible yet") from None
		return _settle(work_item, acker, store, port, env[0], existing)
	ref = ErpnextDocumentRef(doctype=PAYMENT_ENTRY, name=name)
	acker.created = ref
	problem = _verification_problem(port, name, body)
	if problem:
		return acker.reconcile(ref, f"verification failed: {problem}")
	_record(store, work_item, ref)
	return acker.posted(ref)


@dataclass(frozen=True)
class _Intent:
	"""The work item in ERPNext's terms."""

	company: str
	supplier: str
	posting_date: str
	refs: tuple[tuple[str, str], ...]


def _lookup(work_item: PostingWorkItem, port: SupplierPaymentPort) -> list[ExistingPayment]:
	"""The documents that carry this payment's key. While that is unknown the payment is never refused:
	Backend-Core would offer the debt again although ERPNext may already have paid it."""
	try:
		if not port.indexes_ready():
			raise PurchaseTransient("the unique provenance index is absent")
		return port.existing_payments(work_item.source_system, work_item.external_id)
	except PurchaseTransient:
		raise
	except Exception as exc:
		raise PurchaseTransient(f"existing payments could not be read: {type(exc).__name__}") from exc


def _resolve(
	work_item: PostingWorkItem,
	body: SupplierPaymentPosting,
	port: SupplierPaymentPort,
	site_tz: str,
	*,
	check_outstanding: bool,
) -> _Intent:
	problem = payment_shape_problem(work_item, body)
	if problem:
		raise _refuse("invalid_shape", problem)
	try:
		posting_date = posting_stamp(work_item.business_date, body.recorded_at, site_tz).posting_date
	except ValueError as exc:
		raise _refuse("invalid_shape", str(exc)) from exc
	company = port.company()
	supplier = port.ensure_supplier(body.supplier)
	refs = _references(work_item, body, port, supplier, check_outstanding=check_outstanding)
	return _Intent(company, supplier, posting_date, refs)


def _settle(
	work_item: PostingWorkItem,
	acker: _Acker,
	store: IdempotencyStore,
	port: SupplierPaymentPort,
	site_tz: str,
	existing: list[ExistingPayment],
) -> str:
	"""Ack a payment ERPNext already has. It is never refused, whatever became of its supplier, invoices or credits
	since: a refusal says that no money was booked."""
	body = work_item.supplier_payment
	assert body is not None
	try:
		intent = _resolve(work_item, body, port, site_tz, check_outstanding=False)
	except PurchaseTransient:
		raise
	except PurchaseRefused as exc:
		decision = _unmatched(existing, f"{exc.code}: {exc.message}")
	except Exception as exc:
		raise PurchaseTransient(f"the payment could not be compared: {type(exc).__name__}") from exc
	else:
		decision = classify_payment(existing, intent.supplier, intent.posting_date, body.amount, intent.refs)
	return _existing(work_item, acker, store, port, decision, body)


def _unmatched(docs: list[ExistingPayment], why: str) -> _Decision:
	doc = next((d for d in docs if d.docstatus == 1), docs[0])
	if len(docs) == 1 and doc.in_flight:
		return _Decision("in_flight", doc)
	return _Decision("reconcile", doc, f"{doc.name} exists and can no longer be compared: {why}")


def _accounts(
	body: SupplierPaymentPosting, port: SupplierPaymentPort, company: str, supplier: str
) -> tuple[str, str]:
	"""The paying and the payable account; a foreign currency or a missing account refuses the payment."""
	currency = port.company_currency(company)
	if body.currency_code != currency:
		raise _refuse(
			"currency_mismatch", f"the payment is in {body.currency_code}, the Company posts in {currency}"
		)
	paid_from = port.paying_account(body.method, company)
	if not paid_from:
		raise _refuse(
			"unmapped_bucket",
			"the Company has no Mode of Payment Cash account"
			if body.method == "cash"
			else "the Company has no default bank account",
		)
	paid_to = port.payable_account(company, supplier)
	if not paid_to:
		raise _refuse("unmapped_bucket", f"no payable account for Supplier {supplier!r}")
	return paid_from, paid_to


def _references(
	work_item: PostingWorkItem,
	body: SupplierPaymentPosting,
	port: SupplierPaymentPort,
	supplier: str,
	*,
	check_outstanding: bool,
) -> tuple[tuple[str, str], ...]:
	"""The Payment Entry's rows: each invoice with its amount, then each debit note with its amount negative."""
	return (
		*_allocations(work_item, body, port, supplier, check_outstanding=check_outstanding),
		*_credits(work_item, body, port, supplier, check_outstanding=check_outstanding),
	)


def _credits(
	work_item: PostingWorkItem,
	body: SupplierPaymentPosting,
	port: SupplierPaymentPort,
	supplier: str,
	*,
	check_outstanding: bool,
) -> list[tuple[str, str]]:
	out: list[tuple[str, str]] = []
	for credit in body.credits:
		key = credit.return_external_id
		if not key.startswith("supplier_return:"):
			raise _refuse("invalid_shape", f"credit {key!r} is not a supplier return")
		found = port.posted_invoices(work_item.source_system, key)
		if not found or any(d.docstatus == 0 for d in found):
			raise PurchaseTransient(f"the debit note of {key} is not posted yet")
		note = found[0]
		if len(found) != 1 or note.docstatus != 1:
			raise _refuse("credit_not_available", f"the debit note of {key} is cancelled or posted twice")
		if note.supplier != supplier:
			raise _refuse("credit_not_available", f"{note.name} is of {note.supplier!r}, not {supplier!r}")
		left = -Decimal(note.outstanding)
		if check_outstanding and Decimal(credit.amount) > left:
			raise _refuse(
				"credit_not_available",
				f"{credit.amount} used from {note.name}, which has {max(left, 0)} left",
			)
		out.append((note.name, f"-{credit.amount}"))
	return out


def _allocations(
	work_item: PostingWorkItem,
	body: SupplierPaymentPosting,
	port: SupplierPaymentPort,
	supplier: str,
	*,
	check_outstanding: bool,
) -> tuple[tuple[str, str], ...]:
	"""Each allocation's Purchase Invoice name and amount, from the invoices the Connector posted."""
	out: list[tuple[str, str]] = []
	for allocation in body.allocations:
		found = port.posted_invoices(work_item.source_system, allocation.invoice_external_id)
		submitted = [d for d in found if d.docstatus == 1]
		if not found or (not submitted and any(d.docstatus == 0 for d in found)):
			raise PurchaseTransient(f"invoice {allocation.invoice_external_id} is not posted yet")
		if len(submitted) != 1:
			raise _refuse(
				"invoice_not_payable",
				f"invoice {allocation.invoice_external_id} is cancelled or posted more than once",
			)
		invoice = submitted[0]
		if invoice.supplier != supplier:
			raise _refuse(
				"invoice_not_payable",
				f"invoice {allocation.invoice_external_id} is from {invoice.supplier!r}, not {supplier!r}",
			)
		if check_outstanding and Decimal(allocation.amount) > Decimal(invoice.outstanding):
			raise _refuse(
				"over_allocated",
				f"{allocation.amount} allocated to {invoice.name}, which has {invoice.outstanding} outstanding",
			)
		out.append((invoice.name, allocation.amount))
	return tuple(out)


def _verification_problem(port: SupplierPaymentPort, name: str, body: SupplierPaymentPosting) -> str | None:
	debit = port.supplier_debit(name)
	if Decimal(debit) != Decimal(body.amount):
		return f"the Supplier is debited {debit}, the payment is {body.amount}"
	return None


def _existing(
	work_item: PostingWorkItem,
	acker: _Acker,
	store: IdempotencyStore,
	port: SupplierPaymentPort,
	decision: _Decision,
	body: SupplierPaymentPosting,
) -> str:
	doc = decision.document
	assert doc is not None
	if decision.action == "in_flight":
		raise PurchaseTransient(f"{doc.name} is being posted")
	ref = ErpnextDocumentRef(doctype=PAYMENT_ENTRY, name=doc.name)
	acker.created = ref  # it exists: a failure from here reconciles it (an unconfirmed ack: ``ack_sender``)
	if decision.action == "reconcile":
		return acker.reconcile(ref, decision.message)
	problem = _verification_problem(port, doc.name, body)
	if problem:
		return acker.reconcile(ref, f"verification failed on the existing document: {problem}")
	_record(store, work_item, ref)
	return acker.posted(ref)
