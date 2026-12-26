# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""Frappe-coupled posting glue — ⏳ BENCH-VALIDATION (T031/T032/T041/T051/T090).

This is the ONLY posting module that imports ``frappe``. It composes the pure-Python core
(contracts / transport / builder / idempotency / reasons / uom) into the live posting flow
against an ERPNext site:

  - T031 — submit the built Sales Invoice on ERPNext (interim SI-only; rider R1).
  - T032 — ack ``posted`` + ``documentRef`` over ``connectorAckOutcome``.
  - T041 — duplicate ``posted`` echoes the existing ``documentRef`` (no second document).
  - T051 — transient → ``failed_transient``; non-retryable → ``permanently_rejected`` + reason.
  - T090 — structured logs + signals carrying the DP2 ``request_id`` correlation; no secrets.

⚠️ NOT RUN AND NOT CLAIMED PASSING IN THIS LANE. This machine has no Frappe bench
(standing-rules §6); these paths are validated on a staging ERPNext v15 site. The frappe
import below intentionally fails at local import time — that is expected and is why this
module is isolated from the locally-tested core.

This module does NOT register any hook (FR-014 — ``hooks.py`` stays empty; the poller
``scheduler_event`` is the deferred [GATED] T093) and does NOT define a DocType (the
idempotency-store DocType is the deferred [GATED] T020). It RECEIVES an
:class:`IdempotencyStore` adapter; it does not create one.
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
from decimal import Decimal
from typing import NamedTuple

import frappe

from .batch_policy import (
	BatchPostingMismatch,
	TrackedLineRejected,
	assert_batches_belong,
	assert_tracking_postable,
	is_batch_item,
	line_tracking,
	return_batch_intents,
	sale_batch_intents,
	verify_batch_postings,
)
from .builder import LineDiscountNotPostable, SaleTaxNotPosted, UnmappedUnit, build_sales_invoice
from .contracts import ErpnextDocumentRef, OutcomeAckRequest, PostingWorkItem
from .credit_reversal import (
	adjustment_of,
	assert_credit_note_amounts,
	assert_debt_lowered,
	is_credit_reversal,
	outstanding_for_self,
	payer_of,
)
from .errors import UnmappedPayer
from .frappe_count_port import FrappeCountPort
from .frappe_exceptions import _dup_provenance_exceptions, _transient_exceptions
from .frappe_refusals import refusal_code
from .give_back_item import GIVE_BACK_ITEM_CODE, GIVE_BACK_ITEM_FIELDS, resolve_give_back_item
from .idempotency import IdempotencyConflict, IdempotencyStore, key_for, provenance_id
from .payer import resolve_payer_customer
from .posting_time import PostingClock, PostingStamp, apply_stamp, raise_to_original, stamp_for
from .reasons import FailureKind, scrub_message, to_rejection_reason
from .representation_check import (
	ExpectedInvoice,
	RepresentationMismatch,
	check_representation,
	expected_from_payload,
	persisted_from_doc,
	replay_exemptions,
	with_line_tax_rates,
)
from .resolution_check import InvoiceLine, InvoiceSnapshot, check_existing, check_replayed_representation
from .return_builder import (
	GiveBackItem,
	GiveBackItemNotConfigured,
	MissingRefundTenders,
	PromotionAmountNotPostable,
	ReturnResolvers,
	ReturnTaxNotPosted,
	build_return_invoice,
)
from .reversal_builder import build_reversing_invoice, reversal_stamp_source
from .reversal_policy import UnsupportedReversal, assert_reversal_supported
from .stock_ledger_policy import StockLedgerMismatch, verify_stock_ledger
from .stock_policy import (
	ReturnLineMismatch,
	UnsupportedTrackedItem,
	link_return_to_original,
	link_void_to_original,
	mirror_company,
	original_line_taxes,
	tracking_item_codes,
)
from .tender import (
	SETTLED_FIELDS,
	CoverageMismatch,
	SettlementDrift,
	TenderMismatch,
	TenderModeMap,
	UnmappedTender,
	assert_partially_settled,
	assert_settled,
	payments_total,
	redemption_ids_in_row_order,
	tender_refs_in_row_order,
)
from .transport import PostingFeedClient
from .uom import (
	MoneyConformanceError,
	PreResolvedWarehouse,
	StoreCustomerMap,
	UnmappedStore,
	UnresolvedWarehouse,
	UomMap,
)
from .vat_policy import (
	ITEM_TEMPLATE_TITLES,
	SITE_TEMPLATE_TITLE,
	LineTemplateMissing,
	LineTreatmentNotPostable,
	PageHeld,
	UnsupportedTaxRows,
	VatRow,
	hold_reason,
	item_template_matches,
	line_tax_rates,
	vat_from_invoice_rows,
	vat_from_template_rows,
)
from .warehouse_policy import FrozenWarehouseRejected, assert_postable_warehouse

_SALES_INVOICE = "Sales Invoice"
# RT-1688: the per-tenant VAT switch is this template's ``disabled`` flag (provisioner/vat.py).
_VAT_TEMPLATE_DOCTYPE = "Sales Taxes and Charges Template"
_TAX_ROW_FIELDS = ["charge_type", "account_head", "rate", "included_in_print_rate"]
_SIGNAL_RECOVERED = "posting.recovered"

# RT-1692: the purchase kinds (posting feed 1.19.0-draft), each posted by its own leg (``purchase_posting``).
PURCHASE_KINDS = frozenset({"purchase_receipt", "purchase_invoice", "supplier_payment", "purchase_return"})
# RT-1703: the opening balance kinds (posting feed 1.21.0-draft), each posted by its own leg (``opening_posting``).
OPENING_KINDS = frozenset({"opening_stock", "opening_ledger"})


def _ack_key(work_item: PostingWorkItem, outcome: str) -> str:
	"""The connectorAckOutcome Idempotency-Key — required on EVERY ack (012, F-004).

	Codex-P1: the key must be **per-outcome**, not per-sale. One sale legitimately yields
	`failed_transient` then `posted` on a re-offer; reusing one key across DIFFERENT outcomes
	returns `409 idempotency_key_conflict` (resolution-concepts.md §4), which would make the
	recovery `posted` ack unreachable after any transient. Keying on `(workItemRef, outcome)`
	keeps each logical outcome's key stable (so a dropped-response resend of the SAME ack still
	dedupes) while letting a later different outcome use its own key. NOT per-attempt — a
	per-attempt nonce would break resend dedup.

	RT-171: ``failed_transient`` is the one outcome that legitimately repeats for one work-item —
	DP2 re-offers it after each transient, and each re-offer is a NEW logical ack that must reach
	the handler (it re-heads the row and spends one unit of DP2's retry budget). Backend-Core's
	ack route is ``@Idempotent``: a second ``{workItemRef}:failed_transient`` would be REPLAYED
	from the stored response without running the handler, leaving the row pending forever. So the
	transient key also carries the offer's ``itemCursor``: stable across resends of ONE offer (resend
	dedup still holds) and different across re-offers (DP2 issues a new cursor per offer). The
	terminal ``posted`` / ``permanently_rejected`` keys are unchanged — they happen at most once.

	RT-333: "at most once" holds per frozen resolution version. An operator re-resolution makes
	the v2 attempt a NEW logical ack whose body echoes v2: under the v1 key it would be answered
	``409 idempotency_key_conflict`` and never reach the handler. So a versioned work item's
	terminal keys carry ``:v{n}`` (stable across resends of one version); an unversioned (legacy)
	work item keeps the plain key. The transient key already changes per offer.
	"""
	if outcome == "failed_transient":
		return f"{work_item.work_item_ref}:failed_transient:{work_item.item_cursor}"
	if work_item.resolution_version is not None:
		return f"{work_item.work_item_ref}:{outcome}:v{work_item.resolution_version}"
	return f"{work_item.work_item_ref}:{outcome}"


def _warehouse_for(work_item: PostingWorkItem, warehouses: PreResolvedWarehouse):
	"""RT-331: the frozen warehouse from the feed (012 1.6.0-draft), else the local store map."""
	frozen = work_item.sale.warehouse_ref
	if frozen is None:
		return warehouses.for_store
	return lambda _store_id: dict(frozen)


def _assert_frozen_warehouse(work_item: PostingWorkItem, company: str) -> None:
	"""⏳ BENCH-VALIDATION. RT-434: a feed ``warehouseRef`` must be a leaf Warehouse of ``company``.

	The preflight checks only the local map's Warehouses; a frozen one arrives per item, so it is
	checked here, before insert (:mod:`warehouse_policy`). A work item without one (pre-freeze, local
	map) reads nothing. A transient read error propagates and acks ``failed_transient``.
	"""
	frozen = work_item.sale.warehouse_ref
	if frozen is None:
		return
	name = frozen["name"]
	row = frappe.db.get_value("Warehouse", name, ["company", "is_group"], as_dict=True)
	assert_postable_warehouse(name, row, company)


class _NotCompared:
	"""A unit / customer / tender map stand-in for a replay rebuild (RT-378): what it feeds is never
	compared there.

	Payments are not part of the representation check; UOM and customer are exempt on replay
	(``replay_exemptions``: the frozen resolution carries neither). So a replay needs no current map,
	and a map changed since the sale cannot turn a matching replay into a failure. It echoes its input
	(a string) so the pure builders still run.
	"""

	@staticmethod
	def resolve(value: str) -> str:
		return value

	@staticmethod
	def for_store(value: str) -> str:
		return value

	@staticmethod
	def payer(value: str) -> str:
		"""RT-419: the payer link IS the Customer name, so a replay compares the persisted customer with it
		and reads no Customer row: a payer disabled after posting cannot break the replay."""
		return value


class _WarehouseNotCompared:
	"""The warehouse map stand-in for a replay rebuild: the warehouse is exempt (RT-331 owns it), but
	the builders need a ``{doctype, name}`` identity."""

	@staticmethod
	def for_store(value: str) -> dict:
		return {"doctype": "Warehouse", "name": value}


class SiteCompanyNotConfigured(Exception):
	"""Global Defaults has no ``default_company``: a sale cannot be posted on an explicit company.

	A plain configuration rejection (``validation``) before insert: nothing was persisted, so it is
	not a D1 representation mismatch.
	"""


def _invoice_snapshot(document_ref: ErpnextDocumentRef) -> InvoiceSnapshot:
	"""⏳ BENCH-VALIDATION. Read an existing Sales Invoice back from the database (RT-331 + RT-378).

	A document that no longer exists reads as not submitted (docstatus 0), as the RT-331 read did,
	so it acks ``reconciliation_required`` rather than being re-offered forever.
	"""
	missing = getattr(frappe, "DoesNotExistError", None)
	try:
		doc = frappe.get_doc(_SALES_INVOICE, document_ref.name)
	except Exception as exc:
		if missing is not None and isinstance(exc, missing):
			return InvoiceSnapshot(docstatus=0, items=())
		raise
	return InvoiceSnapshot(
		docstatus=int(doc.get("docstatus") or 0),
		items=tuple(
			InvoiceLine(
				item_code=r.get("item_code"), warehouse=r.get("warehouse"), line_ref=r.get("rt_line_ref")
			)
			for r in doc.get("items") or ()
		),
		representation=persisted_from_doc(doc),
		update_stock=bool(doc.get("update_stock")),
		is_return=bool(doc.get("is_return")),
	)


def _site_company() -> str | None:
	"""⏳ BENCH-VALIDATION. The site default company (Global Defaults ``default_company``)."""
	return frappe.db.get_single_value("Global Defaults", "default_company")


def _sale_company() -> str:
	"""The company a Retail Tower SALE is posted on, set explicitly in the payload (RT-378 finding 2).

	One source of truth with the representation check. A blank site default fails closed
	(:class:`SiteCompanyNotConfigured` → ``validation``, before insert); a transient read error is
	``failed_transient`` (read inside the submit stage).
	A store→company map is a future extension.
	"""
	company = _site_company()
	if not company:
		raise SiteCompanyNotConfigured(
			"the site default company (Global Defaults default_company) is not configured — rejected as "
			"validation before insert (RT-378: every sale is posted on an explicit company)"
		)
	return company


def _replay_company(work_item: PostingWorkItem) -> str | None:
	"""⏳ BENCH-VALIDATION. The company an EXISTING credit note must be on: its original invoice's
	(``None`` when unknown: the replay cannot be verified). A sale's company is exempt on replay
	(``replay_exemptions``): today's site default is not a frozen value."""
	if work_item.kind != "reversal":
		return None
	original = _resolve_original_invoice(work_item)
	return frappe.db.get_value(_SALES_INVOICE, original, "company") if original else None


def _replay_expected(
	work_item: PostingWorkItem,
	company: str | None,
	held_taxes: tuple[tuple[str, str, str, bool], ...] = (),
) -> ExpectedInvoice:
	"""Rebuild the payload with the pure builders and take its representation (RT-378, B.3).

	No current map is consulted (:class:`_NotCompared`): every field it would feed is exempt. The
	sale's tenders are dropped too: payments are never compared, and a sale posted before RT-78 may
	carry tenders that do not sum to its lines (``TenderMismatch`` would make it unverifiable). A
	return keeps its refund tenders, which its builder requires.

	RT-419: a payer-bearing sale keeps its tenders, and so does its void (RTV-112). Their coverage checks
	need them, there are no pre-RT-419 sales of that shape to be unverifiable, and the customer stays
	compared (:func:`replay_exemptions`): the payer link is the Customer name.

	RTV-134: when the existing invoice carries the VAT row (``held_taxes``), each line is held to its VAT rate.
	"""
	if not work_item.sale.responsibilities:
		work_item = dataclasses.replace(work_item, sale=dataclasses.replace(work_item.sale, tenders=()))
	if work_item.kind == "reversal":
		stand_in = _NotCompared()
		payload = _build_reversal(
			work_item,
			None,
			uom_map=stand_in,
			warehouses=_WarehouseNotCompared(),
			customers=stand_in,
			tenders=stand_in,
			give_back_item=_give_back_item_not_compared,
		)
		payload = {**payload, "company": company}
	else:
		payload = build_sales_invoice(
			work_item,
			uom_for=_NotCompared.resolve,
			warehouse_for=_WarehouseNotCompared.for_store,
			customer_for=_NotCompared.for_store,
			mode_of_payment_for=_NotCompared.resolve,
			company=company,
			payer_customer_for=_NotCompared.payer,
		)
	expected = expected_from_payload(payload, exempt=replay_exemptions(work_item))
	if len(held_taxes) != 1:
		return expected
	return with_line_tax_rates(expected, _replay_line_rates(work_item, payload, account=held_taxes[0][1]))


def _replay_line_rates(work_item: PostingWorkItem, payload: dict, *, account: str) -> list[object]:
	"""What each line of an existing VAT invoice must be taxed at: a sale by its category, a credit note as its
	original row. ``None`` = not known (an older feed, or an original that cannot be paired), not compared."""
	if work_item.kind == "sale_post":
		return [line_tax_rates(line.vat_treatment, account) for line in work_item.sale.lines]
	unknown: list[object] = [None] * len(payload["items"])
	kind = work_item.reversal_of.reversal_kind if work_item.reversal_of is not None else None
	original = _resolve_original_invoice(work_item) if kind in ("void", "return") else None
	if not original:
		return unknown
	try:
		return original_line_taxes(payload["items"], _original_rows(original), by_ref=kind == "return")
	except ReturnLineMismatch:
		return unknown  # posted before the line references existed: checked as it was before


class _CannotVerify(Exception):
	"""The existing invoice cannot be verified now: unreadable, or its expected representation cannot
	be rebuilt (e.g. no company known). Not a mismatch: retried (RT-378 review finding 1)."""


def _existing_mismatch(work_item: PostingWorkItem, document_ref: ErpnextDocumentRef) -> str | None:
	"""The existing invoice's identity and representation (RT-331, RT-378), then its Stock Ledger (RT-1285).

	The invoice is read ONCE. Returns the first mismatch reason, or ``None`` when the document matches. Raises
	:class:`_CannotVerify` when any of it cannot be read now (retried, never assumed to match).
	"""
	try:
		snapshot = _invoice_snapshot(document_ref)
		company = _replay_company(work_item)
	except Exception as exc:
		raise _CannotVerify(str(exc)) from exc
	mismatch = _existing_representation_mismatch(work_item, snapshot, company)
	if mismatch is not None:
		return mismatch
	try:
		return _existing_stock_mismatch(work_item, document_ref, snapshot)
	except Exception as exc:
		raise _CannotVerify(f"the Stock Ledger cannot be read: {exc}") from exc


def _existing_representation_mismatch(
	work_item: PostingWorkItem, snapshot: InvoiceSnapshot, company: str | None
) -> str | None:
	"""RT-331 identity first (versioned work items only), then the RT-378 representation.

	Returns the mismatch reason, or ``None`` when the document matches. Raises :class:`_CannotVerify`
	when the expected representation cannot be rebuilt.
	"""
	if work_item.resolution_version is not None:
		identity = check_existing(work_item, snapshot)
		if identity is not None:
			return identity
	try:
		held = snapshot.representation.taxes if snapshot.representation is not None else ()
		expected = _replay_expected(work_item, company, held)
	except Exception as exc:  # incl. RepresentationMismatch for an unknown company
		raise _CannotVerify(f"expected representation cannot be rebuilt: {exc}") from exc
	return check_replayed_representation(snapshot, expected)


def _existing_stock_mismatch(
	work_item: PostingWorkItem, document_ref: ErpnextDocumentRef, snapshot: InvoiceSnapshot
) -> str | None:
	"""⏳ BENCH-VALIDATION. RT-1285 (G8-4): a persisted invoice is held to the same Stock Ledger check as a new one.

	Replay, lost-ack recovery and duplicate-provenance recovery all come through here. A mismatch is reported as
	``stock_ledger: ...`` and acked ``reconciliation_required``: the document stays, never cancelled or amended
	(893). A document that is not submitted or moves no stock has nothing to check here (the identity and
	representation checks own the docstatus).
	"""
	if snapshot.docstatus != 1 or not snapshot.update_stock:
		return None
	try:
		_verify_stock_ledger(
			document_ref.name,
			inward=snapshot.is_return,
			frozen_warehouse=_frozen_warehouse(work_item),
			persisted=True,
		)
	except StockLedgerMismatch as exc:
		return f"stock_ledger: {exc}"
	return None


def _frozen_warehouse(work_item: PostingWorkItem) -> str | None:
	"""RT-1285: the Warehouse a SALE's stock rows must post on, when the feed froze one (RT-331).

	A credit note restores each row to its ORIGINAL row's Warehouse (the reversal builder copies it), so its rows
	are checked against their own Warehouse, as is a sale without a frozen ref (the local store map).
	"""
	frozen = work_item.sale.warehouse_ref
	if work_item.kind != "sale_post" or frozen is None:
		return None
	return frozen["name"]


def _ack_existing(
	client: PostingFeedClient,
	work_item: PostingWorkItem,
	document_ref: ErpnextDocumentRef,
	correlation_id: str,
	signal: str,
) -> str:
	"""Ack a work item whose invoice ALREADY exists (replay guard or duplicate-provenance recovery).

	RT-331: "matching provenance alone proves identity candidate, not correctness". When Backend-Core
	sent a frozen resolution (``resolution_version``), the existing invoice is verified against it
	first: a mismatch (or an unsubmitted document) acks ``reconciliation_required`` with the existing
	``documentRef`` — never a second document; an unreadable invoice acks ``failed_transient`` so
	Backend-Core re-offers it — never a blind ``posted``.
	RT-378: every replay, versioned or not, is also held to the persisted representation (Item, qty,
	rate, amount, list price, no discount or margin, currency, company, no tax row, grand total). An
	unversioned work item (no frozen resolution) skips only the RT-331 identity checks. An invoice
	posted before RT-377 (``ignore_pricing_rule`` 0) gets the reduced field set. When the expected
	representation cannot be rebuilt, the document cannot be verified: ``failed_transient`` like an
	unreadable invoice, so DP2's retry budget ends it as repairable. ``reconciliation_required`` is
	only for a real mismatch.
	"""
	try:
		mismatch = _existing_mismatch(work_item, document_ref)
	except _CannotVerify as exc:  # retry later, never assume the document matches.
		return _ack_verify_transient(client, work_item, correlation_id, exc)
	if mismatch is not None:
		return _ack_reconciliation(client, work_item, document_ref, correlation_id, mismatch)
	return _ack_posted(client, work_item, document_ref, correlation_id, signal)


def _commit_before_ack() -> None:
	"""RT-458 (RT-382 F-1): make the item's ERPNext effects durable before Backend-Core hears of them.

	⏳ BENCH-VALIDATION. The scheduler tick is one transaction: ``ScheduledJobType.execute`` commits on
	success and rolls back on ANY exception. Acking while it was still open let a later failure in the
	tick (the next ack, the next page pull) roll back an invoice Backend-Core already held ``posted`` —
	with its Stock Ledger/GL, its Posting Log row and its naming-series value, so the next invoice took
	the lost sale's name. Committing here, after submit, ``record_posted`` and the RT-378 read-back,
	means a later failure can only lose un-acked work, which Backend-Core still re-offers; a failure
	between this commit and the ack is the designed lost-ack replay (the Posting Log replay guard).

	Called only by the acks that report an existing document (``posted``, ``reconciliation_required``,
	and the read-back ``failed_transient``). A rejection never commits: its insert was already rolled
	back to the RT-48 savepoint, so "rejected" still means "nothing posted". A commit failure is NOT
	caught: it propagates with no ack sent, and the item stays pending in Backend-Core.
	"""
	frappe.db.commit()


def _ack_posted(
	client: PostingFeedClient,
	work_item: PostingWorkItem,
	document_ref: ErpnextDocumentRef,
	correlation_id: str,
	signal: str,
	**fields,
) -> str:
	_commit_before_ack()  # RT-458
	client.ack_outcome(
		work_item.work_item_ref,
		OutcomeAckRequest.posted(document_ref, resolution_version=work_item.resolution_version),
		idempotency_key=_ack_key(work_item, "posted"),
	)
	_log_signal(signal, work_item, correlation_id, document_ref=document_ref.name, **fields)
	return "posted"


def _tender_evidence(work_item: PostingWorkItem) -> dict:
	"""RT-361 / RT-264 D4: a sale's ``tenderRef`` per payment row, for the Connector's own log only.

	``tender_refs[i]`` is the tender behind payment row ``idx = i + 1`` (``None`` for a legacy tender).
	Empty for a reversal or a sale without any ``tenderRef``: tenderRef is never written to ERPNext.
	RT-1330: a sale with a voucher tender also logs ``redemption_ids`` (same row order, ``None`` for a
	tender that is not a voucher); it too stays out of the ERPNext document.
	Only for an invoice this run built from these tenders: a replayed or existing invoice's payment
	rows are not compared, so its rows are never attributed to the incoming refs.
	"""
	tenders = work_item.sale.tenders
	if work_item.kind != "sale_post":
		return {}
	evidence: dict = {}
	if any(t.tender_ref for t in tenders):
		evidence["tender_refs"] = tender_refs_in_row_order(tenders)
	if any(t.redemption_id for t in tenders):
		evidence["redemption_ids"] = redemption_ids_in_row_order(tenders)
	return evidence


def _ack_verify_transient(
	client: PostingFeedClient, work_item: PostingWorkItem, correlation_id: str, exc: BaseException
) -> str:
	"""The invoice could not be read back: ``failed_transient`` so Backend-Core re-offers it.

	RT-458: after a fresh submit the invoice and its Posting Log row exist, so they are committed first
	and the re-offer resolves through the replay guard (on a replay the commit has nothing to write).
	"""
	_commit_before_ack()
	client.ack_outcome(
		work_item.work_item_ref,
		OutcomeAckRequest.failed_transient(resolution_version=work_item.resolution_version),
		idempotency_key=_ack_key(work_item, "failed_transient"),
	)
	_log_signal("posting.verify.transient", work_item, correlation_id, detail=scrub_message(str(exc)))
	return "failed_transient"


def _ack_reconciliation(
	client: PostingFeedClient,
	work_item: PostingWorkItem,
	document_ref: ErpnextDocumentRef,
	correlation_id: str,
	mismatch: str,
) -> str:
	"""An ERP document exists but does not match: ``reconciliation_required``, never cancelled or amended."""
	# Bounded + scrubbed like every other reason (RT-48: 1..1000 chars).
	reason = to_rejection_reason(FailureKind.VALIDATION, message=mismatch)
	_commit_before_ack()  # RT-458: the document stays as ERPNext holds it — durable before the ack
	client.ack_outcome(
		work_item.work_item_ref,
		OutcomeAckRequest.reconciliation_required(
			document_ref, reason, resolution_version=work_item.resolution_version
		),
		idempotency_key=_ack_key(work_item, "reconciliation_required"),
	)
	_log_signal(
		"posting.reconciliation_required",
		work_item,
		correlation_id,
		level="error",  # Frappe v15 drops INFO outside the dev server (RT-409)
		document_ref=document_ref.name,
		category=reason.category,
		reason_message=reason.message,  # the same scrubbed, bounded text sent on the wire (Gate G4)
	)
	return "reconciliation_required"


def _ack_submitted(
	client: PostingFeedClient,
	work_item: PostingWorkItem,
	sinv,
	expected: ExpectedInvoice,
	correlation_id: str,
) -> str:
	"""RT-378 after submit: read the invoice back from the database before acking ``posted``.

	⏳ BENCH-VALIDATION. ERPNext validates again on submit (RT-376 saw a Pricing Rule reprice there),
	so the in-memory check after insert is not proof. A mismatch acks ``reconciliation_required`` and
	the document stays as ERPNext holds it (684). An unreadable invoice acks ``failed_transient``.
	"""
	document_ref = ErpnextDocumentRef(doctype=_SALES_INVOICE, name=sinv.name)
	try:
		sinv.reload()
		mismatch = check_representation(expected, persisted_from_doc(sinv))
	except Exception as exc:
		return _ack_verify_transient(client, work_item, correlation_id, exc)
	if mismatch is not None:
		return _ack_reconciliation(client, work_item, document_ref, correlation_id, mismatch)
	return _ack_posted(
		client, work_item, document_ref, correlation_id, "posting.posted", **_tender_evidence(work_item)
	)


def _find_posted_invoice(work_item: PostingWorkItem) -> ErpnextDocumentRef | None:
	"""Resolve the already-submitted Sales Invoice for this work-item's provenance (G5/F-002 recovery).

	Looks up by the `(rt_source_system, rt_external_id)` idempotency anchor — a hit IS the same
	logical posting. The `rt_external_id` value is the #28 discriminator `provenance_id(work_item)`:
	`external_id` for a `sale_post` (UNCHANGED forward recovery), `work_item_ref` for a `reversal`.
	This MUST mirror what the builder wrote (`reversal_builder` writes the same `provenance_id`),
	else a reversal crash-recovery would match the ORIGINAL forward SI by `external_id` and echo it
	(re-introducing the #28 silent mis-success on the dup path). Returns the document_ref to echo,
	or None if no submitted SI exists.
	"""
	name = frappe.db.get_value(
		_SALES_INVOICE,
		{
			"rt_source_system": work_item.source_system,
			"rt_external_id": provenance_id(work_item),
			"docstatus": 1,
		},
		"name",
	)
	if not name:
		return None
	return ErpnextDocumentRef(doctype=_SALES_INVOICE, name=name)


# Sale build errors that are a non-retryable ``validation`` rejection (never a guessed value).
_SALE_BUILD_VALIDATION_ERRORS = (
	MoneyConformanceError,
	UnresolvedWarehouse,
	UnmappedStore,
	UnmappedTender,
	TenderMismatch,
	UnmappedPayer,  # RT-419: a null, blank, unknown, disabled or frozen payer; never the store's Customer
	CoverageMismatch,  # RT-419: Σ tenders + Σ responsibilities differs from the lines
	LineDiscountNotPostable,  # RT-857 / OD-28-13: fail closed, never a total off by a minor unit
	SaleTaxNotPosted,  # RT-1312 F5 / D3: no tax rows, so a taxed line is never posted net
)


# Reversal build errors that are a non-retryable ``validation`` rejection (never a guessed value).
_REVERSAL_BUILD_VALIDATION_ERRORS = (
	MoneyConformanceError,
	UnresolvedWarehouse,
	UnmappedStore,
	UnmappedTender,
	TenderMismatch,
	CoverageMismatch,  # RTV-112: cash paid back + debt cancelled differs from the reversed lines
	LineDiscountNotPostable,  # RT-857: a void / refund composes on the sale builder
	SaleTaxNotPosted,  # RT-1312 F5: ... and so inherits its tax guard
	UnsupportedTaxRows,  # RT-1688: the original carries tax rows the credit note cannot copy exactly
	MissingRefundTenders,
	ReturnTaxNotPosted,
	PromotionAmountNotPostable,  # OD-11 (RT-1340): a clawback or give-back above its bound or off the minor unit
)


def _build_sale_or_recover(key, work_item: PostingWorkItem, *, store: IdempotencyStore, **build):
	"""RTV-134: :func:`_build_sale_or_reject`, but a line whose VAT category cannot be posted is refused, or
	offered again when the site is what is wrong, only after the look for an invoice that already exists (a crash
	before the Posting Log)."""
	try:
		return _build_sale_or_reject(work_item, **build)
	except (LineTreatmentNotPostable, LineTemplateMissing) as exc:
		return _recover_or_reject_unsupported(
			work_item,
			key,
			exc,
			client=build["client"],
			store=store,
			correlation_id=build["correlation_id"],
			offer_again=isinstance(exc, LineTemplateMissing),
		)


def post_work_item(
	work_item: PostingWorkItem,
	*,
	client: PostingFeedClient,
	store: IdempotencyStore,
	uom_map: UomMap,
	warehouses: PreResolvedWarehouse,
	customers: StoreCustomerMap,
	tenders: TenderModeMap,
	correlation_id: str,
) -> str:
	"""Post one work-item to ERPNext and ack the outcome. Returns the resulting outcome string.

	⏳ BENCH-VALIDATION — exercises live ``frappe`` APIs; validated on staging, not locally.
	``tenders`` is the RT-10 D5 tender → Mode of Payment map (RT-78): a sale carrying tenders is
	settled on the invoice and an unmapped method fails closed. A void does not use it — it pays
	back the original invoice's own payment rows.
	"""
	# RT-1422: an `inventory_count` chunk posts a native Stock Reconciliation through its own leg, which
	# does its own Draft-aware provenance lookup (the Posting Log replay guard below is for sales).
	if work_item.kind == "inventory_count":
		return _post_count(
			work_item, client=client, store=store, uom_map=uom_map, correlation_id=correlation_id
		)

	# RT-1514: a `transfer_dispatch` or `transfer_receive` item posts a native Stock Entry through its own leg,
	# which does its own Draft-aware provenance lookup (the Posting Log replay guard below is for sales).
	# RTV-32: a `stock_write_off` item is the same kind of Stock Entry ("Material Issue"), through its own leg.
	# Backend-Core does not emit it until its release default and the tenant switch allow it.
	if work_item.kind in ("transfer_dispatch", "transfer_receive", "stock_write_off"):
		leg = _post_write_off if work_item.kind == "stock_write_off" else _post_transfer
		return leg(work_item, client=client, store=store, uom_map=uom_map, correlation_id=correlation_id)

	# RT-1692: a purchase kind posts ERPNext's native buying document (Purchase Receipt, Purchase Invoice, Payment
	# Entry, or the return pair) through its own leg, which does its own Draft-aware provenance lookup. The
	# heartbeat still holds every purchase kind back until Backend-Core emits them.
	if work_item.kind in PURCHASE_KINDS:
		return _post_purchase(
			work_item, client=client, store=store, uom_map=uom_map, correlation_id=correlation_id
		)

	# RT-1703: an opening kind posts ERPNext's own opening documents (Stock Reconciliation "Opening Stock", opening
	# invoices, an "Opening Entry" Journal Entry) through its own leg. The heartbeat holds both kinds back until the
	# opening write identity lands; approved for lab and synthetic tenants only (RT-1684 comment 19798).
	if work_item.kind in OPENING_KINDS:
		return _post_opening(
			work_item, client=client, store=store, uom_map=uom_map, correlation_id=correlation_id
		)

	# RTV-111: a drawer cash fact of a shift posts as one Journal Entry through its own leg. Backend-Core does not
	# emit it until its release default and the tenant switch allow it.
	if work_item.kind == "drawer_cash":
		return _post_drawer_cash(
			work_item, client=client, store=store, tenders=tenders, correlation_id=correlation_id
		)

	key = key_for(work_item)

	# T041 — idempotent replay: an already-posted key echoes the existing documentRef.
	replayed = _replay_guard(work_item, key, client=client, store=store, correlation_id=correlation_id)
	if replayed is not None:
		return replayed

	# F-001 — a `reversal` work-item posts a REVERSING document (a return Sales Invoice,
	# `is_return=1`), NOT a fresh positive Sales Invoice (012: kind=reversal). Arc A S1 routes it
	# to the dedicated reversal leg below. Any unknown kind still fails closed.
	if work_item.kind == "reversal":
		return _post_reversal(
			work_item,
			client=client,
			store=store,
			uom_map=uom_map,
			warehouses=warehouses,
			customers=customers,
			tenders=tenders,
			correlation_id=correlation_id,
		)
	if work_item.kind != "sale_post":
		return _reject(
			client,
			work_item,
			correlation_id,
			FailureKind.OTHER,
			f"work-item kind {work_item.kind!r} not supported (012 kinds: sale_post, reversal, inventory_count, "
			"transfer_dispatch, transfer_receive)",
		)

	# Build the Sales-Invoice payload from the pure-Python core (no frappe in the build).
	# build_sales_invoice self-validates money (FR-009), raises on an unmapped unit (FR-008) or a
	# non-conformant amount, and warehouse_for raises UnresolvedWarehouse on a store with no
	# pre-resolved warehouse (rider R5 — should have DLQ'd in DP2). All are non-retryable;
	# only a transient read of the site clock acks failed_transient (:func:`_build_or_reject`).
	built = _build_sale_or_recover(
		key,
		work_item,
		store=store,
		client=client,
		uom_map=uom_map,
		warehouses=warehouses,
		customers=customers,
		tenders=tenders,
		correlation_id=correlation_id,
	)
	if isinstance(built, str):
		return built  # the rejection outcome
	stamp, doc_payload = built
	_log_stamp_adjustments(stamp, work_item, correlation_id)

	# RT-48 / RT-47 D4 — the sale moves stock, so a serial Item fails closed and a batch Item posts
	# only with its feed Batch (RT-452; ERPNext would otherwise auto-pick one, i.e. guess). After the
	# replay guard, before insert. Then T031 — submit on ERPNext (interim SI-only; rider R1 — no
	# Payment Entry here), record in the Posting Log and ack (T032).
	return _submit_and_record(
		work_item,
		key,
		doc_payload,
		prepare=lambda payload: _on_sale_company(work_item, payload),
		client=client,
		store=store,
		correlation_id=correlation_id,
	)


def _post_count(
	work_item: PostingWorkItem,
	*,
	client: PostingFeedClient,
	store: IdempotencyStore,
	uom_map: UomMap,
	correlation_id: str,
) -> str:
	"""RT-1422 — post one ``inventory_count`` chunk (⏳ BENCH-VALIDATION: the port reads and writes ERPNext)."""
	from .count_flow import post_count_work_item

	outcome = post_count_work_item(
		work_item,
		client=client,
		store=store,
		port=FrappeCountPort(),
		site_tz=frappe.utils.get_system_timezone(),
		uom_map=uom_map,
	)
	_log_signal("posting.count", work_item, correlation_id, outcome=outcome)
	return outcome


def _post_transfer(
	work_item: PostingWorkItem,
	*,
	client: PostingFeedClient,
	store: IdempotencyStore,
	uom_map: UomMap,
	correlation_id: str,
) -> str:
	"""RT-1514 — post one transfer leg (⏳ BENCH-VALIDATION: the port reads and writes ERPNext)."""
	from .frappe_transfer_port import FrappeTransferPort
	from .transfer_flow import post_transfer_work_item

	outcome = post_transfer_work_item(
		work_item,
		client=client,
		store=store,
		port=FrappeTransferPort(),
		site_tz=frappe.utils.get_system_timezone(),
		uom_map=uom_map,
	)
	_log_signal("posting.transfer", work_item, correlation_id, outcome=outcome)
	return outcome


def _post_write_off(
	work_item: PostingWorkItem,
	*,
	client: PostingFeedClient,
	store: IdempotencyStore,
	uom_map: UomMap,
	correlation_id: str,
) -> str:
	"""RTV-32 — post one hand write-off (the port reads and writes ERPNext)."""
	from .frappe_write_off_port import FrappeWriteOffPort
	from .write_off_flow import post_write_off_work_item

	outcome = post_write_off_work_item(
		work_item,
		client=client,
		store=store,
		port=FrappeWriteOffPort(),
		site_tz=frappe.utils.get_system_timezone(),
		uom_map=uom_map,
	)
	_log_signal("posting.write_off", work_item, correlation_id, outcome=outcome)
	return outcome


def _post_purchase(
	work_item: PostingWorkItem,
	*,
	client: PostingFeedClient,
	store: IdempotencyStore,
	uom_map: UomMap,
	correlation_id: str,
) -> str:
	"""RT-1692 — post one purchase document (⏳ BENCH-VALIDATION: the port reads and writes ERPNext)."""
	from .frappe_purchase_port import FrappePurchasePort
	from .purchase_posting import post_purchase_work_item

	outcome = post_purchase_work_item(
		work_item,
		client=client,
		store=store,
		port=FrappePurchasePort(),
		site_tz=frappe.utils.get_system_timezone(),
		uom_map=uom_map,
	)
	_log_signal("posting.purchase", work_item, correlation_id, outcome=outcome)
	return outcome


def _post_opening(
	work_item: PostingWorkItem,
	*,
	client: PostingFeedClient,
	store: IdempotencyStore,
	uom_map: UomMap,
	correlation_id: str,
) -> str:
	"""RT-1703 — post one opening work item (⏳ BENCH-VALIDATION: the port reads and writes ERPNext)."""
	from .frappe_opening_port import FrappeOpeningPort
	from .opening_posting import post_opening_work_item

	outcome = post_opening_work_item(
		work_item, client=client, store=store, port=FrappeOpeningPort(), uom_map=uom_map
	)
	_log_signal("posting.opening", work_item, correlation_id, outcome=outcome)
	return outcome


def _post_drawer_cash(
	work_item: PostingWorkItem,
	*,
	client: PostingFeedClient,
	store: IdempotencyStore,
	tenders: TenderModeMap,
	correlation_id: str,
) -> str:
	"""RTV-111 — post one drawer cash fact (the port reads and writes ERPNext)."""
	from .drawer_cash_flow import post_drawer_cash_work_item
	from .frappe_drawer_cash_port import FrappeDrawerCashPort

	try:
		cash_mode = tenders.resolve("cash")
	except UnmappedTender:
		cash_mode = None  # the leg refuses it, after it has looked for an entry that already posted
	outcome = post_drawer_cash_work_item(
		work_item, client=client, store=store, port=FrappeDrawerCashPort(cash_mode)
	)
	_log_signal("posting.drawer_cash", work_item, correlation_id, outcome=outcome)
	return outcome


def _replay_guard(
	work_item: PostingWorkItem,
	key,
	*,
	client: PostingFeedClient,
	store: IdempotencyStore,
	correlation_id: str,
) -> str | None:
	"""T041 replay guard: the outcome for an already-posted key, or ``None`` to post it now.

	RT-1312 Phase 2 item 6 (RT-1125 R-04): a transient error reading the Posting Log acks
	``failed_transient`` instead of raising out of the page. Only the read is guarded, never an ack.
	"""
	try:
		existing = store.get_document_ref(key)
	except _transient_exceptions() as exc:
		return _ack_transient(client, work_item, correlation_id, exc)
	if existing is None:
		return None
	return _ack_existing(client, work_item, existing, correlation_id, "posting.replay")


def _build_sale_or_reject(
	work_item: PostingWorkItem,
	*,
	client: PostingFeedClient,
	uom_map: UomMap,
	warehouses: PreResolvedWarehouse,
	customers: StoreCustomerMap,
	tenders: TenderModeMap,
	correlation_id: str,
) -> tuple[PostingStamp, dict] | str:
	"""Build the sale's Sales-Invoice payload; a build error returns its rejection outcome string instead.

	UnmappedStore (F-009): a store with no configured Customer fails closed → validation, exactly like
	an unresolved warehouse — never fabricate a customer (Principle VI). RT-78: an unmapped tender
	method (D5) or a tender total that differs from the lines (amendment 4a) is the same — the
	connector never guesses a mode or forces a match.
	"""

	def build() -> tuple[PostingStamp, dict]:
		stamp = _posting_stamp(work_item, work_item.sale.business_date)
		vat = _site_vat()  # RT-1688: the tenant's VAT switch, read at build time
		_assert_categories_given(vat, work_item.sale.lines)
		doc_payload = build_sales_invoice(
			work_item,
			uom_for=uom_map.resolve,
			warehouse_for=_warehouse_for(work_item, warehouses),
			customer_for=customers.for_store,
			posting_stamp=stamp,
			mode_of_payment_for=tenders.resolve,
			payer_customer_for=_NotCompared.payer,  # existence is read in the submit stage
			vat=vat,
			vat_templates=_line_templates(vat, work_item.sale.lines),
		)
		return stamp, doc_payload

	return _build_or_reject(
		work_item, build, _SALE_BUILD_VALIDATION_ERRORS, client=client, correlation_id=correlation_id
	)


def _assert_payer_postable(work_item: PostingWorkItem) -> None:
	"""⏳ BENCH-VALIDATION. RT-419: the payer's Customer must exist under exactly that name, enabled and unfrozen.

	``payerExternalRef`` IS the Customer name, so the pure build already carries it as the debtor
	(:meth:`_NotCompared.payer`); this is the one ERPNext read. It runs in the submit stage, before insert
	(:func:`_on_sale_company`), like the RT-434 warehouse check, so a transient read acks
	``failed_transient`` and a failure is :class:`UnmappedPayer`, which :func:`_submit_or_reject` recovers
	(an invoice already submitted under this provenance, e.g. a crash before the Posting Log row, then the
	payer disabled) or rejects as ``validation`` for this item only. A sale without responsibilities reads
	nothing.
	"""
	if work_item.kind != "sale_post":
		return
	for responsibility in work_item.sale.responsibilities:
		ref = responsibility.payer_external_ref  # the builder already refused a null or blank link
		row = frappe.db.get_value("Customer", ref, ["name", "disabled", "is_frozen"], as_dict=True)
		resolve_payer_customer(ref, row)


def _on_sale_company(work_item: PostingWorkItem, doc_payload: dict) -> dict:
	"""The sale payload on its explicit company (RT-378 finding 2: the site default).

	Runs inside the submit stage (:func:`_submit_or_reject`), so a transient DB error is
	failed_transient and a blank default is validation (SiteCompanyNotConfigured), before insert.
	RT-434: a feed warehouseRef is checked against that company here, before insert. RT-419: so is the
	payer's Customer.
	"""
	company = _sale_company()
	_assert_frozen_warehouse(work_item, company)
	_assert_payer_postable(work_item)
	return {**doc_payload, "company": company}


def _build_or_reject(
	work_item: PostingWorkItem,
	build,
	validation_errors: tuple[type[BaseException], ...],
	*,
	client: PostingFeedClient,
	correlation_id: str,
) -> tuple[PostingStamp, dict] | str:
	"""Run a pure ``build`` → ``(stamp, payload)``; a build error returns its rejection outcome instead.

	The shared fail-closed mapping of both legs: a transient database error (the site clock read by
	:func:`_posting_stamp`) → ``failed_transient`` (RT-1312 Phase 2 item 6); an unmapped unit →
	``unmapped_unit``; a ``validation_errors`` member → ``validation``; anything else → ``other``. The
	final ``except Exception`` guarantees no build error escapes the terminal-outcome invariant
	(Codex-P2 / SC-001 / Principle VI).
	"""
	try:
		return build()
	except _transient_exceptions() as exc:
		return _ack_transient(client, work_item, correlation_id, exc)
	except LineTreatmentNotPostable, LineTemplateMissing:
		raise  # RTV-134: the sale leg looks for an existing invoice before it answers
	except (GiveBackItemNotConfigured, VatTemplateInvalid) as exc:
		# RT-1340 owner decision: a missing or wrong give-back Item is re-offered, not rejected (the
		# Compatibility Profile warns; Backend-Core's retry budget bounds the wait). RT-1688: so is a sale
		# of a VAT-registered tenant whose VAT template is broken: never posted without its VAT.
		return _ack_transient(client, work_item, correlation_id, exc)
	except UnmappedUnit as exc:
		return _reject(client, work_item, correlation_id, FailureKind.UNMAPPED_UNIT, _exception_message(exc))
	except validation_errors as exc:
		return _reject(client, work_item, correlation_id, FailureKind.VALIDATION, _exception_message(exc))
	except Exception as exc:  # any other build error is non-retryable — never let it escape.
		return _reject(client, work_item, correlation_id, FailureKind.OTHER, _exception_message(exc))


class _Submitted(NamedTuple):
	"""A Sales Invoice this run submitted, with the representation ERPNext must hold (RT-378)."""

	sinv: object
	document_ref: ErpnextDocumentRef
	expected: ExpectedInvoice


def _submit_and_record(
	work_item: PostingWorkItem,
	key,
	doc_payload: dict,
	*,
	client: PostingFeedClient,
	store: IdempotencyStore,
	correlation_id: str,
	prepare=None,
	credit: _CreditSettlement | None = None,
) -> str:
	"""The shared tail of both legs: batch guard → submit → record in the Posting Log → ack.

	``prepare`` (the sale's explicit company) runs inside the submit stage, after the batch guard.
	"""
	# RT-48 / RT-452 — the batch policy before insert; a rejection returns its outcome string.
	batch_intents = _guard_tracked_items(doc_payload, work_item, client, correlation_id)
	if isinstance(batch_intents, str):
		return batch_intents  # the rejection outcome
	submitted = _submit_or_reject(
		work_item,
		key,
		doc_payload,
		batch_intents,
		prepare=prepare,
		credit=credit,
		client=client,
		store=store,
		correlation_id=correlation_id,
	)
	if isinstance(submitted, str):
		return submitted  # the failure outcome
	return _record_and_ack(
		work_item, key, submitted, client=client, store=store, correlation_id=correlation_id
	)


def _submit_or_reject(
	work_item: PostingWorkItem,
	key,
	doc_payload: dict,
	batch_intents: dict[int, str],
	*,
	prepare,
	credit: _CreditSettlement | None = None,
	client: PostingFeedClient,
	store: IdempotencyStore,
	correlation_id: str,
) -> _Submitted | str:
	"""Submit on ERPNext; a failure acks its outcome and returns that outcome string instead.

	The `unique_rt_si_provenance` index spans ALL Sales Invoices (incl. is_return=1), so a second
	submit of the SAME key collides and is recovered the same way on both legs — and because the
	reversal builder writes the reversal's work_item_ref into rt_external_id (#28 re-key), a reversal
	does NOT collide with the original SI's slot.

	FrozenWarehouseRejected, UnmappedPayer (the payer's Customer read) and SiteCompanyNotConfigured are
	raised only by the sale's ``prepare``
	(:func:`_on_sale_company`); on the reversal leg those clauses never match.
	"""
	try:
		if prepare is not None:
			doc_payload = prepare(doc_payload)
		# RT-378: what ERPNext must persist (a reversal: company = the original's, linked).
		expected = expected_from_payload(doc_payload)
		sinv = _submit_atomically(
			doc_payload,
			expected,
			batch_intents,
			expected_outstanding=_expected_outstanding(work_item),
			frozen_warehouse=_frozen_warehouse(work_item),
			credit=credit,
		)
		document_ref = ErpnextDocumentRef(doctype=_SALES_INVOICE, name=sinv.name)
	except _transient_exceptions() as exc:
		# T051 — transient (timeout/lock) → failed_transient; DP2 re-offers (no self-retry).
		return _ack_transient(client, work_item, correlation_id, exc)
	except (FrozenWarehouseRejected, UnmappedPayer) as exc:
		# RT-434 — the feed warehouseRef is a group / other-company / missing Warehouse: nothing was
		# inserted. An invoice already submitted under this provenance (a crash before record_posted,
		# then the Warehouse changed) is recovered, never rejected; otherwise reject as validation.
		# RT-419 — the same for a payer Customer that was disabled, frozen or removed since the invoice was
		# submitted: ERPNext must not hold an invoice that Backend-Core is told was rejected.
		return _recover_or_reject_unsupported(
			work_item, key, exc, client=client, store=store, correlation_id=correlation_id
		)
	except (
		SettlementDrift,
		RepresentationMismatch,
		BatchPostingMismatch,
		StockLedgerMismatch,
		SiteCompanyNotConfigured,
	) as exc:
		# RT-78 — ERPNext's computed totals left change/outstanding/write-off on a settled invoice.
		# RT-378 / D1 — ERPNext holds a value Retail Tower did not send ("representation: ...");
		# RT-452 — ERPNext posted another Batch or quantity than the intent (never a success);
		# RT-1285 — a stock row's Stock Ledger Entry is missing, extra, on another Warehouse or moved another qty;
		# SiteCompanyNotConfigured is a plain config rejection (no default company), before insert.
		# _submit_atomically already rolled the insert back; nothing was submitted. Caught BEFORE the
		# dup-provenance clause, whose fallback catches Exception on a frappe missing those names.
		return _reject(client, work_item, correlation_id, FailureKind.VALIDATION, _exception_message(exc))
	except _dup_provenance_exceptions() as exc:
		# GATE G5 / F-002 — the crash-window recovery. The `unique_rt_si_provenance` index rejected
		# a SECOND submit of an already-posted document (a crash between the FIRST submit and
		# record_posted left no Posting Log row, so the replay guard found nothing). This is NOT a
		# rejection: a matching SI already exists. Resolve to it (echo its documentRef), back-fill
		# the Posting Log so future re-offers fast-path through the replay guard, and fall through to
		# the normal `posted` ack. Catching this BEFORE frappe.ValidationError is load-bearing —
		# UniqueValidationError ⊂ ValidationError, so the generic handler would otherwise FALSELY
		# reject a legitimately-posted sale (Principle VI inversion).
		return _recover_duplicate_provenance(
			work_item, key, exc, client=client, store=store, correlation_id=correlation_id
		)
	except frappe.ValidationError as exc:  # type: ignore[attr-defined]
		# T051 — validation failure → permanently_rejected / validation, or closed_period (RTV-171).
		return _reject(client, work_item, correlation_id, _submit_refusal_kind(exc), _exception_message(exc))
	except Exception as exc:  # any OTHER error is non-retryable (F-005), not transient.
		# Decision table row 9: an unclassified non-retryable error → permanently_rejected / other.
		return _reject(client, work_item, correlation_id, FailureKind.OTHER, _exception_message(exc))
	return _Submitted(sinv, document_ref, expected)


def _submit_refusal_kind(exc: BaseException) -> FailureKind:
	"""A closed period is named as such; a frozen Customer is not a period, so it stays ``validation``."""
	try:
		closed = type(exc).__name__ != "PartyFrozen" and refusal_code(exc) == "closed_period"
	except Exception:  # naming the refusal must never cost the outcome its ack
		closed = False
	return FailureKind.CLOSED_PERIOD if closed else FailureKind.VALIDATION


def _record_and_ack(
	work_item: PostingWorkItem,
	key,
	submitted: _Submitted,
	*,
	client: PostingFeedClient,
	store: IdempotencyStore,
	correlation_id: str,
) -> str:
	"""Record the posting in the Posting Log, then ack it (T032) once the persisted invoice is verified.

	A concurrent double-record (another worker recorded a different ref for this key first) is
	resolved by echoing the recorded ref, verified against the frozen resolution like any other
	existing document (RT-331).

	F-002 (the crash-BETWEEN-submit-and-record window) is CLOSED by the `unique_rt_si_provenance`
	index on Sales Invoice + the `_dup_provenance_exceptions` recovery in :func:`_submit_or_reject`:
	if a crash here leaves no Posting Log row, a DP2 re-offer's second submit fails on the unique
	index, is caught, and resolves to the existing SI (no duplicate). Gate G5 holds against both
	concurrent double-record (this IdempotencyConflict echo) and the crash window.
	"""
	try:
		store.record_posted(key, submitted.document_ref)
	except IdempotencyConflict as conflict:
		return _ack_existing(client, work_item, conflict.existing, correlation_id, "posting.conflict")
	# RT-378 read-back before `posted`; the DP2 sale fact is never mutated.
	return _ack_submitted(client, work_item, submitted.sinv, submitted.expected, correlation_id)


def _ack_transient(
	client: PostingFeedClient, work_item: PostingWorkItem, correlation_id: str, exc: BaseException
) -> str:
	"""T051 — a transient submit or read failure acks ``failed_transient`` (per-offer key, RT-171).

	RT-1312 Phase 2 item 6: every read stage maps a :func:`_transient_exceptions` error here first,
	so DP2 re-offers the item instead of it being rejected or aborting the page.
	"""
	client.ack_outcome(
		work_item.work_item_ref,
		OutcomeAckRequest.failed_transient(resolution_version=work_item.resolution_version),
		idempotency_key=_ack_key(work_item, "failed_transient"),
	)
	_log_signal("posting.transient", work_item, correlation_id, detail=scrub_message(str(exc)))
	return "failed_transient"


def _resolve_original_invoice(work_item: PostingWorkItem) -> str | None:
	"""Resolve the ORIGINAL submitted Sales Invoice this reversal targets (Arc A S1).

	⏳ BENCH-VALIDATION. Looks up the forward SI by the reversed sale's provenance
	``(reversal_of.source_system, reversal_of.external_id)`` — the 012 ``reversalOf`` anchor, which
	is the original sale's ``(sourceSystem, externalId)``, NOT this reversal work-item's own id.
	Returns the original SI's ERPNext docname for ``return_against``, or None if none is found
	(the caller never posts a reversal against a sale that was never posted — RT-172: it acks
	``failed_transient`` so DP2 re-offers it once the original posts).
	"""
	if work_item.reversal_of is None:  # an upstream contract violation for kind=reversal.
		return None
	return frappe.db.get_value(
		_SALES_INVOICE,
		{
			"rt_source_system": work_item.reversal_of.source_system,
			"rt_external_id": work_item.reversal_of.external_id,
			"docstatus": 1,
		},
		"name",
	)


def _post_reversal(
	work_item: PostingWorkItem,
	*,
	client: PostingFeedClient,
	store: IdempotencyStore,
	uom_map: UomMap,
	warehouses: PreResolvedWarehouse,
	customers: StoreCustomerMap,
	tenders: TenderModeMap,
	correlation_id: str,
) -> str:
	"""Post one ``reversal`` work-item as a return Sales Invoice (credit note). Returns the outcome.

	⏳ BENCH-VALIDATION — this leg exercises live ``frappe`` APIs and CANNOT run in this
	environment (no Frappe bench; standing-rules §6). It mirrors the sale_post path exactly:
	replay-guard → build (pure ``build_reversing_invoice``) → resolve original for return_against →
	``insert().submit()`` → record_posted → ack ``posted``; transient/validation/dup/other handling
	mirrors the forward path; a reversal whose original sale has no submitted invoice YET is never
	posted (Principle VI) — RT-172 acks it ``failed_transient`` so DP2 re-offers it within its retry
	budget, instead of rejecting a reversal that only arrived before its original. Idempotency reuses the SAME ``store`` replay
	primitive but keyed on the reversal work-item's ``(source_system, work_item_ref)`` (Connector
	#28 re-key via :func:`key_for` — the top-level ``external_id`` on a reversal is the ORIGINAL
	sale's id and would collide with its replay slot). No new primitive (Arc A §4); a
	reversal→original is N:1 but each reversal request is 1:1 with its key.
	"""
	key = key_for(work_item)

	# Replay guard: an already-posted reversal key echoes the existing reversing-doc ref (T041).
	replayed = _replay_guard(work_item, key, client=client, store=store, correlation_id=correlation_id)
	if replayed is not None:
		return replayed

	# RT-71 (RT-14 F1 / D8) — an amount-only refund would credit the WHOLE sale (the feed carries
	# every sale line and no refund amount). Reject it before building anything. AFTER the replay
	# guard, so an already-posted legacy refund still echoes its document.
	try:
		assert_reversal_supported(work_item)
	except UnsupportedReversal as exc:
		return _recover_or_reject_unsupported(
			work_item, key, exc, client=client, store=store, correlation_id=correlation_id
		)

	# Build the reversing payload from the pure core (no frappe in the build). Same fail-closed
	# mapping as the forward path: a transient DB error → failed_transient (RT-1312 Phase 2 item 6);
	# unmapped unit → unmapped_unit; money/warehouse/store → validation; anything else → other. A final `except Exception` guarantees the terminal-outcome invariant.
	built = _build_reversal_or_reject(
		work_item,
		client=client,
		uom_map=uom_map,
		warehouses=warehouses,
		customers=customers,
		tenders=tenders,
		correlation_id=correlation_id,
	)
	if isinstance(built, str):
		return built  # the rejection outcome
	stamp, doc_payload = built

	# Resolve the original SI for `return_against`. The pure builder cannot do this lookup (no DB
	# hit there), so it is applied here, on the bench leg, before insert. A reversal work-item with
	# no `reversalOf` is an upstream contract violation — rejected as validation, never re-offered.
	if work_item.reversal_of is None:
		return _reject(
			client,
			work_item,
			correlation_id,
			FailureKind.VALIDATION,
			"reversal work-item carries no reversalOf (return_against unresolvable)",
		)
	try:
		original_name = _resolve_original_invoice(work_item)
	except _transient_exceptions() as exc:  # RT-1312 Phase 2 item 6: never abort the page
		return _ack_transient(client, work_item, correlation_id, exc)
	if original_name is None:
		# RT-172 — the reversed sale has no submitted Sales Invoice YET (e.g. its own posting is
		# still pending or retrying). Posting against it would be a silent inconsistency (Principle
		# VI), but rejecting it would strand a reversal that merely arrived first. Nothing is built
		# into ERPNext: ack `failed_transient` (per-offer key, RT-171) so DP2 re-offers it; DP2's
		# POSTING_RETRY_BUDGET bounds the wait and ends it as retry_budget_exhausted, not validation.
		return _ack_awaiting_original(client, work_item, correlation_id)
	doc_payload["return_against"] = original_name

	# RT-49 (decision 10312) — ERPNext rejects a return timestamped EARLIER than its original. An
	# original posted before RT-49 carries ERPNext's post-day, which can be after the businessDate
	# stamp; raise to it (equal is allowed). Applies to every reversal kind.
	try:
		original_date, original_time = _read_original_posting(original_name)
		stamp = raise_to_original(stamp, original_date, original_time)
		doc_payload = apply_stamp(doc_payload, stamp)
	except _transient_exceptions() as exc:  # RT-1312 Phase 2 item 6: a retryable read, re-offered
		return _ack_transient(client, work_item, correlation_id, exc)
	except Exception as exc:  # a read failure must not escape the terminal-outcome invariant.
		return _reject(client, work_item, correlation_id, FailureKind.OTHER, _exception_message(exc))
	_log_stamp_adjustments(stamp, work_item, correlation_id)

	# RT-48 / RT-47 D5 — a full void mirrors the original's update_stock (a legacy update_stock=0
	# sale never fabricates a stock restoration) and, RT-80, its disable_rounded_total (a pre-RT-80
	# rounded sale is reversed with its own Round Off), and links each line to its original row so
	# ERPNext's per-line over-return cap applies. A refund stays update_stock=0 and unlinked (its
	# line semantics belong to RT-14/RT-16). Any line mismatch fails closed.
	# RT-16 / RT-14 D6 — a partial return links each row to the original row with the same
	# rt_line_ref (identity), restores to that row's warehouse and mirrors update_stock.
	linked = _link_original_or_reject(
		work_item, doc_payload, original_name, client=client, correlation_id=correlation_id
	)
	if isinstance(linked, str):
		return linked  # the rejection outcome
	doc_payload = linked

	# RT-452 / G7-10 — a batch row carries no Batch of its own: ERPNext rebuilds the original row's
	# Batch through sales_invoice_item, so the original row must hold exactly one in its bundle.
	# Then submit, record and ack exactly like the forward path (:func:`_submit_or_reject`: the
	# crash-window recovery is keyed on the reversal's work_item_ref provenance, #28 re-key).
	credit = _CreditSettlement(original_name) if is_credit_reversal(work_item) else None
	return _submit_and_record(
		work_item,
		key,
		doc_payload,
		prepare=None if credit is None else lambda payload: credit.choose(work_item, payload),
		credit=credit,
		client=client,
		store=store,
		correlation_id=correlation_id,
	)


def _build_reversal_or_reject(
	work_item: PostingWorkItem,
	*,
	client: PostingFeedClient,
	uom_map: UomMap,
	warehouses: PreResolvedWarehouse,
	customers: StoreCustomerMap,
	tenders: TenderModeMap,
	correlation_id: str,
) -> tuple[PostingStamp, dict] | str:
	"""Build the reversing payload; a build error returns its rejection outcome string instead.

	RT-16: a return without refundTenders, or priced other than unitPrice x qty, is rejected like an
	unmapped store — never posted as an outstanding credit note or at a guessed amount.
	"""

	def build() -> tuple[PostingStamp, dict]:
		# RT-16 / RT-63: the reversal's own recordedAt + businessDate (RT-49 fallback when absent).
		stamp = stamp_for(*reversal_stamp_source(work_item), _posting_clock())
		doc_payload = _build_reversal(
			work_item,
			stamp,
			uom_map=uom_map,
			warehouses=warehouses,
			customers=customers,
			tenders=tenders,
			vat=_original_vat(work_item),  # RT-1688: the credit note copies its original's tax treatment
		)
		return stamp, doc_payload

	return _build_or_reject(
		work_item, build, _REVERSAL_BUILD_VALIDATION_ERRORS, client=client, correlation_id=correlation_id
	)


def _link_original_or_reject(
	work_item: PostingWorkItem,
	doc_payload: dict,
	original_name: str,
	*,
	client: PostingFeedClient,
	correlation_id: str,
) -> dict | str:
	"""Link a void/return to its original invoice rows; a failure returns its rejection outcome."""
	kind = work_item.reversal_of.reversal_kind if work_item.reversal_of is not None else None
	if kind in ("void", "return"):
		try:
			original = _read_original_invoice(original_name)
			# RTV-112: a credit sale's credit note only ever lowers the debt of the Customer who owes it.
			if is_credit_reversal(work_item) and original["customer"] != payer_of(work_item):
				return _reject(
					client,
					work_item,
					correlation_id,
					FailureKind.VALIDATION,
					f"the payer {payer_of(work_item)!r} is not the Customer of the original invoice "
					f"{original_name} ({original['customer']!r})",
				)
			doc_payload = _link_to_original(kind, doc_payload, original)
			if is_credit_reversal(work_item):
				# The payer may have been given another receivable account since the sale posted.
				doc_payload = {**doc_payload, "debit_to": original["debit_to"]}
		except _transient_exceptions() as exc:  # RT-1312 Phase 2 item 6: a retryable read, re-offered
			return _ack_transient(client, work_item, correlation_id, exc)
		except ReturnLineMismatch as exc:
			return _reject(client, work_item, correlation_id, FailureKind.VALIDATION, _exception_message(exc))
		except Exception as exc:  # a read failure must not escape the terminal-outcome invariant.
			return _reject(client, work_item, correlation_id, FailureKind.OTHER, _exception_message(exc))

	return doc_payload


def _recover_duplicate_provenance(
	work_item: PostingWorkItem,
	key,
	exc: Exception,
	*,
	client: PostingFeedClient,
	store: IdempotencyStore,
	correlation_id: str,
) -> str:
	"""Crash-window recovery after the ``unique_rt_si_provenance`` index rejected a second submit.

	Resolves to the already-submitted invoice (via :func:`_find_posted_invoice`), back-fills the
	Posting Log row, and acks it. No matching invoice is a non-retryable ``other`` rejection —
	never a fabricated success.
	"""
	try:
		existing = _find_posted_invoice(work_item)
	except _transient_exceptions() as read_exc:  # RT-1312 Phase 2 item 6: never abort the page
		return _ack_transient(client, work_item, correlation_id, read_exc)
	if existing is None:
		return _reject(client, work_item, correlation_id, FailureKind.OTHER, _exception_message(exc))
	document_ref = existing
	try:
		store.record_posted(key, document_ref)  # back-fill the missing Posting Log row
	except IdempotencyConflict as conflict:
		document_ref = conflict.existing
	return _ack_existing(client, work_item, document_ref, correlation_id, _SIGNAL_RECOVERED)


def _ack_awaiting_original(client: PostingFeedClient, work_item: PostingWorkItem, correlation_id: str) -> str:
	"""RT-172: the reversed sale has no submitted invoice yet — ack ``failed_transient``."""
	client.ack_outcome(
		work_item.work_item_ref,
		OutcomeAckRequest.failed_transient(resolution_version=work_item.resolution_version),
		idempotency_key=_ack_key(work_item, "failed_transient"),
	)
	_log_signal(
		"posting.reversal.awaiting_original",
		work_item,
		correlation_id,
		reversal_kind=work_item.reversal_of.reversal_kind,
	)
	return "failed_transient"


def _recover_or_reject_unsupported(
	work_item: PostingWorkItem,
	key,
	exc: Exception,
	*,
	client: PostingFeedClient,
	store: IdempotencyStore,
	correlation_id: str,
	offer_again: bool = False,
) -> str:
	"""Reject an unsupported reversal, unless its invoice already exists (RT-71; Codex P1, PR #46).

	A legacy refund may have been submitted before RT-71 and then crashed before ``record_posted``:
	the Posting Log has no row, so the replay guard missed it, but the Sales Invoice exists under
	this work-item's provenance. Rejecting it would make DP2 disagree with ERPNext, and a later
	``re_post`` could credit the sale twice. So resolve that invoice first and ack it ``posted``
	(back-filling the Posting Log), exactly like the duplicate-provenance recovery. Otherwise nothing
	was posted, and the reversal is rejected as ``validation``.

	RT-434 reuses it for a sale whose feed warehouseRef fails :func:`_assert_frozen_warehouse`. RTV-134:
	``offer_again`` acks ``failed_transient`` instead of rejecting when no invoice exists.
	"""
	try:
		existing = _find_posted_invoice(work_item)
	except _transient_exceptions() as read_exc:  # RT-1312 Phase 2 item 6: never abort the page
		return _ack_transient(client, work_item, correlation_id, read_exc)
	if existing is None and offer_again:
		return _ack_transient(client, work_item, correlation_id, exc)
	if existing is None:
		return _reject(client, work_item, correlation_id, FailureKind.VALIDATION, _exception_message(exc))
	document_ref = existing
	try:
		store.record_posted(key, document_ref)
	except IdempotencyConflict as conflict:
		document_ref = conflict.existing
	return _ack_existing(client, work_item, document_ref, correlation_id, _SIGNAL_RECOVERED)


_SUBMIT_SAVEPOINT = "rt_posting_submit"


class _CreditSettlement:
	"""RTV-112: how one credit sale's credit note lowers the payer's debt. ⏳ BENCH-VALIDATION."""

	def __init__(self, original: str) -> None:
		self.original = original
		self.outstanding_before: object = None
		self.adjustment = Decimal(0)
		self.for_self = 0

	def choose(self, work_item: PostingWorkItem, doc_payload: dict) -> dict:
		"""Lock the original invoice and set ``update_outstanding_for_self`` from what it still owes.

		Nothing is pending here, so the commit only starts a fresh snapshot: the lock is then the first
		read of the transaction, and a payment entered meanwhile is seen, not overwritten.
		"""
		frappe.db.commit()
		self.outstanding_before = frappe.db.get_value(
			_SALES_INVOICE, self.original, "outstanding_amount", for_update=True
		)
		self.adjustment = adjustment_of(work_item)
		self.for_self = outstanding_for_self(self.outstanding_before, self.adjustment)
		return {**doc_payload, "update_outstanding_for_self": self.for_self}

	def assert_amounts(self, sinv, doc_payload: dict) -> None:
		"""Between insert and submit: the cash and the total are exactly the ones sent."""
		payments = doc_payload.get("payments")
		assert_credit_note_amounts(
			{
				**{field: sinv.get(field) for field in SETTLED_FIELDS},
				"currency": sinv.get("currency"),
				"party_account_currency": sinv.get("party_account_currency"),
			},
			paid=payments_total(payments) if payments else "0",
			total=payments_total(doc_payload["items"]),
		)

	def settle(self, sinv) -> None:
		"""After submit: clear ERPNext's false open amount and read both debts back."""
		from erpnext.accounts.utils import update_voucher_outstanding

		sinv.reload()
		if not self.for_self and sinv.is_pos:
			# ERPNext leaves a paid-out credit note open for the debt it already took off the original.
			update_voucher_outstanding(_SALES_INVOICE, sinv.name, sinv.debit_to, "Customer", sinv.customer)
		assert_debt_lowered(
			for_self=self.for_self,
			adjustment=self.adjustment,
			original_before=self.outstanding_before,
			original_after=frappe.db.get_value(_SALES_INVOICE, self.original, "outstanding_amount"),
			credit_note_outstanding=frappe.db.get_value(_SALES_INVOICE, sinv.name, "outstanding_amount"),
		)


def _expected_outstanding(work_item: PostingWorkItem) -> str | None:
	"""RT-419: the payer's share the posted invoice must leave outstanding; ``None`` for any other item.

	The exact sum of the sale's ``responsibilities`` (the builder already proved Σ tenders + Σ
	responsibilities = Σ lines). Only a ``sale_post`` takes the payer path, so a reversal reads ``None``.
	"""
	if work_item.kind != "sale_post" or not work_item.sale.responsibilities:
		return None
	return str(sum((Decimal(r.amount) for r in work_item.sale.responsibilities), Decimal(0)))


def _assert_settlement(sinv, doc_payload: dict, expected_outstanding: str | None) -> None:
	"""Between insert and submit: ERPNext's computed totals must settle the invoice exactly as requested.

	RT-78: a tender-bearing sale is paid in full. RT-419: a payer-bearing sale is paid by its tenders only
	(``0`` for a full-credit sale, which has no payment row) and leaves exactly the payer's share
	outstanding. A tender-unknown sale has nothing to check.
	"""
	totals = {field: sinv.get(field) for field in SETTLED_FIELDS}
	payments = doc_payload.get("payments")
	if expected_outstanding is not None:
		assert_partially_settled(
			{
				**totals,
				"currency": sinv.get("currency"),
				"party_account_currency": sinv.get("party_account_currency"),
			},
			expected_paid=payments_total(payments) if payments else "0",
			expected_outstanding=expected_outstanding,
		)
	elif payments:
		assert_settled(totals, expected_total=payments_total(payments))


def _submit_atomically(
	doc_payload: dict,
	expected: ExpectedInvoice,
	batch_intents: dict[int, str] | None = None,
	*,
	expected_outstanding: str | None = None,
	frozen_warehouse: str | None = None,
	credit: _CreditSettlement | None = None,
):
	"""Insert + submit one Sales Invoice as a unit: on ANY failure, undo it before re-raising (RT-48).

	⏳ BENCH-VALIDATION. A submit can fail PART-WAY. The RT-48 bench run proved it: a missing
	valuation rate raised after the invoice row and its Stock Ledger Entry were written, and the
	scheduler job then committed that half-posted invoice while the connector acked
	``permanently_rejected``. Stock and ERP truth would diverge from the DP2 outcome (Principle VI).
	Rolling back to a savepoint keeps "rejected" meaning "nothing posted", so the later ``re_post``
	repair starts clean. The caller's exception mapping is unchanged.

	RT-378 (D1): after ``insert()`` the document ERPNext computed must hold exactly ``expected``;
	otherwise :class:`RepresentationMismatch` rolls it back like any other failure.

	RT-452 (891/892): after ``submit()`` each batch row in ``batch_intents`` (``{row position: Batch}``)
	must have posted exactly that Batch and quantity; otherwise :class:`BatchPostingMismatch` rolls the
	submitted invoice, its Stock Ledger Entries and bundles back. The ledger exists only after submit.

	RT-1285 (G8-3): then EVERY stock row of a stock-moving invoice must have exactly one live Stock Ledger Entry on
	its Warehouse (the feed's frozen one for a sale) for exactly its signed stock quantity, and no other entry may
	exist; otherwise :class:`StockLedgerMismatch` rolls it back the same way. The batch check runs first, so a
	batch row keeps its RT-452 reason.
	"""
	frappe.db.savepoint(_SUBMIT_SAVEPOINT)
	try:
		sinv = frappe.get_doc(doc_payload)
		sinv.insert()
		# RT-378 first: a repriced paid sale also fails to settle, and D1 requires the
		# "representation:" reason for it, not the settlement one.
		mismatch = check_representation(expected, persisted_from_doc(sinv))
		if mismatch is not None:
			raise RepresentationMismatch(mismatch)
		# RT-78 / RT-419: verify ERPNext's computed totals settle the invoice exactly before submitting.
		if credit is None:
			_assert_settlement(sinv, doc_payload, expected_outstanding)
		else:
			credit.assert_amounts(sinv, doc_payload)
		sinv.submit()
		if batch_intents:
			_verify_batch_postings(sinv.name, batch_intents, inward=bool(doc_payload.get("is_return")))
		if doc_payload.get("update_stock"):
			_verify_stock_ledger(
				sinv.name, inward=bool(doc_payload.get("is_return")), frozen_warehouse=frozen_warehouse
			)
		if credit is not None:
			credit.settle(sinv)
	except BaseException:
		try:
			frappe.db.rollback(save_point=_SUBMIT_SAVEPOINT)
		except Exception:
			# RT-1312 F3: MariaDB rolls a deadlock victim's WHOLE transaction back, so the savepoint
			# no longer exists and ROLLBACK TO SAVEPOINT fails. Finish with a full rollback (nothing
			# un-acked survives a deadlock anyway; acked work was committed per item) and re-raise the
			# ORIGINAL error, so a deadlock still reaches the transient mapping instead of being
			# masked as an unclassified permanent rejection.
			frappe.db.rollback()
		if credit is not None:
			# RTV-112: a savepoint rollback keeps the lock on the original invoice; end the transaction so a
			# payment entered meanwhile is not blocked. Earlier items are already committed.
			frappe.db.rollback()
		raise
	return sinv


def _read_item_tracking(doc_payload: dict) -> dict[str, dict]:
	"""Read ``{item_code: {has_batch_no, has_serial_no}}`` for a stock-moving doc's Items (RT-48).

	⏳ BENCH-VALIDATION. Returns ``{}`` for a doc that does not move stock (nothing to check).
	"""
	codes = tracking_item_codes(doc_payload)
	if not codes or not doc_payload.get("update_stock"):
		return {}
	rows = frappe.get_all(
		"Item",
		filters={"name": ["in", codes]},
		fields=["name", "has_batch_no", "has_serial_no"],
	)
	return {row["name"]: row for row in rows}


def _guard_tracked_items(
	doc_payload: dict,
	work_item: PostingWorkItem,
	client: PostingFeedClient,
	correlation_id: str,
) -> dict[int, str] | str:
	"""Apply the RT-452 batch policy before insert. Returns ``{row position: Batch}``, or the rejection outcome.

	⏳ BENCH-VALIDATION. The decisions are the pure ``batch_policy`` functions; this only reads the
	Item flags, the Batch master and, for a credit note, the original rows' bundles. A serial Item, a
	tracking disagreement or an unusable Batch is ``validation``; a transient read error is
	``failed_transient`` (RT-1312 Phase 2 item 6); any other read failure is non-retryable ``other``
	(never escapes the page). An untracked document reads nothing beyond the Item flags.
	"""
	try:
		tracking = _read_item_tracking(doc_payload)
		lines = line_tracking(work_item, doc_payload)
		assert_tracking_postable(doc_payload, lines, tracking)
		if doc_payload.get("is_return"):
			original_batches = _read_original_batches(doc_payload, tracking)
			return return_batch_intents(doc_payload, lines, tracking, original_batches)
		intents = sale_batch_intents(doc_payload, tracking)
		if intents:
			assert_batches_belong(doc_payload, _read_batch_masters(intents.values()))
		return intents
	except _transient_exceptions() as exc:
		return _ack_transient(client, work_item, correlation_id, exc)
	except (UnsupportedTrackedItem, TrackedLineRejected, ReturnLineMismatch) as exc:
		return _reject(client, work_item, correlation_id, FailureKind.VALIDATION, _exception_message(exc))
	except Exception as exc:
		return _reject(client, work_item, correlation_id, FailureKind.OTHER, _exception_message(exc))


def _read_batch_masters(names) -> dict[str, dict]:
	"""Read ``{Batch name: {item}}`` for the Batches a sale posts (RT-452). ⏳ BENCH-VALIDATION."""
	rows = frappe.get_all("Batch", filters={"name": ["in", sorted(set(names))]}, fields=["name", "item"])
	return {row["name"]: row for row in rows}


def _read_original_batches(doc_payload: dict, tracking: dict[str, dict]) -> dict[str, list[str] | None]:
	"""Read ``{original row name: its bundle's Batches}`` for a credit note's batch rows (G7-10).

	⏳ BENCH-VALIDATION. ``None`` = the original row has no Serial and Batch Bundle. Nothing is read
	for a credit note with no batch row.
	"""
	names = sorted(
		{
			item["sales_invoice_item"]
			for item in doc_payload.get("items") or []
			if item.get("sales_invoice_item") and is_batch_item(tracking.get(item["item_code"]))
		}
	)
	if not names or not doc_payload.get("update_stock"):
		return {}
	rows = frappe.get_all(
		"Sales Invoice Item", filters={"name": ["in", names]}, fields=["name", "serial_and_batch_bundle"]
	)
	bundles = sorted({row["serial_and_batch_bundle"] for row in rows if row.get("serial_and_batch_bundle")})
	entries = _read_bundle_entries(bundles, ["parent", "batch_no"])
	return {
		row["name"]: (
			[entry["batch_no"] for entry in entries if entry["parent"] == row["serial_and_batch_bundle"]]
			if row.get("serial_and_batch_bundle")
			else None
		)
		for row in rows
	}


def _read_bundle_entries(bundles: list[str], fields: list[str]) -> list[dict]:
	"""The Serial and Batch Entries of ``bundles`` (none read for no bundle). ⏳ BENCH-VALIDATION."""
	if not bundles:
		return []
	return frappe.get_all("Serial and Batch Entry", filters={"parent": ["in", bundles]}, fields=fields)


def _verify_batch_postings(invoice: str, batch_intents: dict[int, str], *, inward: bool) -> None:
	"""Read the submitted invoice's rows, live Stock Ledger Entries and bundle entries; verify them (RT-452).

	⏳ BENCH-VALIDATION. Called inside ``_submit_atomically``'s savepoint, so a mismatch rolls back.
	"""
	rows = frappe.get_all(
		"Sales Invoice Item",
		filters={"parent": invoice, "parenttype": _SALES_INVOICE},
		fields=["name", "idx", "stock_qty", "serial_and_batch_bundle"],
	)
	ledger = frappe.get_all(
		"Stock Ledger Entry",
		filters={"voucher_type": _SALES_INVOICE, "voucher_no": invoice, "is_cancelled": 0},
		fields=["voucher_detail_no", "actual_qty", "serial_and_batch_bundle"],
	)
	bundles = sorted({row["serial_and_batch_bundle"] for row in rows if row.get("serial_and_batch_bundle")})
	entries = _read_bundle_entries(bundles, ["parent", "batch_no", "qty"])
	verify_batch_postings(batch_intents, inward=inward, rows=rows, ledger=ledger, entries=entries)


def _verify_stock_ledger(
	invoice: str, *, inward: bool, frozen_warehouse: str | None, persisted: bool = False
) -> None:
	"""Read the invoice's rows, its live Stock Ledger Entries and its Items' stock flag; verify them (RT-1285).

	⏳ BENCH-VALIDATION. Called inside ``_submit_atomically``'s savepoint (a mismatch rolls back) and on a
	persisted invoice by :func:`_existing_stock_mismatch` (``persisted``: a mismatch acks
	``reconciliation_required``; a stock row with no entry is tolerated, see :func:`verify_stock_ledger`).

	RT-1632: a Product Bundle row is held to its Packed Item rows. ERPNext v16 writes one entry per packed stock
	component, naming the bundle's Sales Invoice Item row in ``voucher_detail_no`` (bench evidence on RT-1632), so the
	components' Items are read for their stock flag too.
	"""
	packed = frappe.get_all(
		"Packed Item",
		filters={"parent": invoice, "parenttype": _SALES_INVOICE},
		fields=["idx", "parent_detail_docname", "item_code", "qty"],
	)
	rows = frappe.get_all(
		"Sales Invoice Item",
		filters={"parent": invoice, "parenttype": _SALES_INVOICE},
		fields=["name", "idx", "item_code", "stock_qty", "warehouse"],
	)
	ledger = frappe.get_all(
		"Stock Ledger Entry",
		filters={"voucher_type": _SALES_INVOICE, "voucher_no": invoice, "is_cancelled": 0},
		fields=["voucher_detail_no", "item_code", "actual_qty", "warehouse"],
	)
	codes = sorted({row["item_code"] for row in [*rows, *packed] if row.get("item_code")})
	items = (
		frappe.get_all("Item", filters={"name": ["in", codes]}, fields=["name", "is_stock_item"])
		if codes
		else []
	)
	stock_items = {item["name"] for item in items if item.get("is_stock_item")}
	verify_stock_ledger(
		rows,
		ledger,
		stock_items=stock_items,
		inward=inward,
		frozen_warehouse=frozen_warehouse,
		persisted=persisted,
		packed=packed,
	)


def _posting_clock() -> PostingClock:
	"""The ERPNext site timezone (ERPNext reads ``posting_time`` as site-local) and now (RT-49).

	⏳ BENCH-VALIDATION.
	"""
	return PostingClock(site_tz=frappe.utils.get_system_timezone(), now=datetime.now(UTC))


def _posting_stamp(work_item: PostingWorkItem, business_date: str) -> PostingStamp:
	"""RT-49 rule (``posting_time.stamp_for``) for this work-item on the live site clock."""
	return stamp_for(work_item.sale.occurred_at, business_date, _posting_clock())


def _read_original_posting(name: str) -> tuple[object, object]:
	"""Read the original SI's ``(posting_date, posting_time)`` as stored (RT-49).

	⏳ BENCH-VALIDATION. ``posting_time`` comes back from MariaDB as a ``timedelta``;
	``posting_time.raise_to_original`` normalises it.
	"""
	row = frappe.db.get_value(_SALES_INVOICE, name, ["posting_date", "posting_time"], as_dict=True)
	if not row:
		raise ValueError(f"original Sales Invoice {name!r} not readable for its posting time")
	return row["posting_date"], row["posting_time"]


def _log_stamp_adjustments(stamp: PostingStamp, work_item: PostingWorkItem, correlation_id: str) -> None:
	"""Log a clamped/capped/raised posting stamp at ERROR (Frappe drops lower levels; RT-49 10312).

	A clamp means the store and site timezones disagree (a precondition breach) or the POS clock
	ran ahead; a raise means the original invoice was posted before RT-49 on a later day.
	"""
	if not stamp.adjustments:
		return
	frappe.logger("retail_tower_posting").error(
		{
			"event": "posting.time_adjusted",
			"work_item_ref": work_item.work_item_ref,
			"source_system": work_item.source_system,
			"external_id": work_item.external_id,
			"request_id": correlation_id,
			"adjustments": list(stamp.adjustments),
			"posting_date": stamp.posting_date,
			"posting_time": stamp.posting_time,
		}
	)


def _build_reversal(
	work_item: PostingWorkItem,
	stamp: PostingStamp | None,
	*,
	uom_map: UomMap,
	warehouses: PreResolvedWarehouse,
	customers: StoreCustomerMap,
	tenders: TenderModeMap,
	give_back_item=None,
	vat: VatRow | None = None,
) -> dict:
	"""The pure reversing payload: a partial return (RT-16) or a void/refund credit note.

	A void takes no tender map (its Modes of Payment come from the original invoice, RT-78); a
	return pays its refund out through the CURRENT map (a new cash payout, RT-10 D6).
	``give_back_item`` defaults to the live, checked give-back Item (RT-1340); the replay rebuild
	passes :func:`_give_back_item_not_compared` instead.
	"""
	if work_item.reversal_of is not None and work_item.reversal_of.reversal_kind == "return":
		resolvers = ReturnResolvers(
			uom_for=uom_map.resolve,
			warehouse_for=_warehouse_for(work_item, warehouses),
			customer_for=customers.for_store,
			mode_of_payment_for=tenders.resolve,
			give_back_item=give_back_item or _give_back_item,
		)
		return build_return_invoice(work_item, resolvers, posting_stamp=stamp, vat=vat)
	return build_reversing_invoice(
		work_item,
		uom_for=uom_map.resolve,
		warehouse_for=_warehouse_for(work_item, warehouses),
		customer_for=customers.for_store,
		posting_stamp=stamp,
		vat=vat,
	)


class VatTemplateInvalid(Exception):
	"""RT-1688: the tenant's VAT template is enabled (VAT-registered) but does not hold exactly one
	included On Net Total row. The sale is re-offered (``failed_transient``), never posted without VAT."""


def _site_vat() -> VatRow | None:
	"""⏳ BENCH-VALIDATION. RT-1688: the included VAT row while the site's ``RT VAT 14% included``
	template is enabled for the default company; ``None`` (switch off, or no company: that is refused
	later by :func:`_sale_company`)."""
	company = _site_company()
	if not company:
		return None
	enabled = frappe.get_all(
		_VAT_TEMPLATE_DOCTYPE,
		filters={"company": company, "title": SITE_TEMPLATE_TITLE, "disabled": 0},
		pluck="name",
	)
	if not enabled:
		return None
	name = enabled[0]
	rows = frappe.get_all(
		"Sales Taxes and Charges",
		filters={"parent": name, "parenttype": _VAT_TEMPLATE_DOCTYPE},
		fields=_TAX_ROW_FIELDS,
		order_by="idx asc",
	)
	vat = vat_from_template_rows(name, rows)
	if vat is None:
		raise VatTemplateInvalid(
			f"VAT template {name!r} is enabled but does not hold exactly one included On Net Total row"
		)
	return vat


def _line_templates(vat: VatRow | None, lines) -> dict[str, str]:
	"""RTV-134: ``{VAT category: Item Tax Template}`` for the categories among ``lines`` whose template on the
	site is enabled and holds exactly its one row on the VAT account. A missing or changed one is left out."""
	found: dict[str, str] = {}
	if vat is None:
		return found
	company = _site_company()
	for treatment in sorted({line.vat_treatment for line in lines} & ITEM_TEMPLATE_TITLES.keys()):
		name = frappe.db.get_value(
			"Item Tax Template",
			{"company": company, "title": ITEM_TEMPLATE_TITLES[treatment], "disabled": 0},
			"name",
		)
		if not name:
			continue
		rows = frappe.get_all(
			"Item Tax Template Detail",
			filters={"parent": name, "parenttype": "Item Tax Template"},
			fields=["tax_type", "tax_rate", "not_applicable"],
		)
		if item_template_matches(treatment, vat.account, rows):
			found[treatment] = name
	return found


def _category_required() -> bool:
	settings = frappe.get_doc("Connector Settings")
	return bool(int(getattr(settings, "vat_line_treatment_required", None) or 0))  # absent until migrated


def _assert_categories_given(vat: VatRow | None, lines) -> None:
	"""RTV-134: :func:`hold_page` asks this for the page, but VAT can be turned on after it. Asked again with the VAT
	row the invoice gets, so a line without a category is never posted at 14% on a site that requires one."""
	if vat is not None and any(line.vat_treatment is None for line in lines) and _category_required():
		raise LineTemplateMissing("a line has no VAT category, and this site requires one")


def _has_invoice(work_item: PostingWorkItem) -> bool:
	from .frappe_store import FrappePostingLogStore

	return bool(
		FrappePostingLogStore().get_document_ref(key_for(work_item)) or _find_posted_invoice(work_item)
	)


def hold_page(items) -> None:
	"""RTV-134: raise :class:`PageHeld` when a new sale of the page cannot be taxed as it must be: the site is
	marked "line treatment required" and a line has no category, or a line's Item Tax Template is not right.
	Asked before anything of the page is posted or answered. With VAT off, or no sale on the page, never. A sale
	whose invoice exists already is only answered for, so it holds nothing."""
	lines = [line for item in items if item.kind == "sale_post" for line in item.sale.lines]
	if not lines:
		return
	required = _category_required()
	if not required and all(line.vat_treatment is None for line in lines):
		return
	try:
		vat = _site_vat()
	except VatTemplateInvalid:
		return  # each sale is offered again by itself, as before
	if vat is None:
		return
	templates = _line_templates(vat, lines)
	reason = hold_reason(items, required=required, templates=templates)
	if reason is not None:
		new = [item for item in items if item.kind == "sale_post" and not _has_invoice(item)]
		reason = hold_reason(new, required=required, templates=templates)
	if reason is not None:
		raise PageHeld(reason)


def _original_vat(work_item: PostingWorkItem) -> VatRow | None:
	"""⏳ BENCH-VALIDATION. RT-1688: the ORIGINAL invoice's VAT treatment (``None`` when it has no tax
	row, or is not posted yet: the reversal leg then acks ``failed_transient`` before any insert)."""
	original = _resolve_original_invoice(work_item)
	if not original:
		return None
	rows = frappe.get_all(
		"Sales Taxes and Charges",
		filters={"parent": original, "parenttype": _SALES_INVOICE},
		fields=_TAX_ROW_FIELDS,
		order_by="idx asc",
	)
	if not rows:
		return None
	template = frappe.db.get_value(_SALES_INVOICE, original, "taxes_and_charges")
	# RTV-110: ERPNext refuses a document that names a disabled template, and the switch is that flag. The
	# copied row carries the tax by itself, so after VAT was switched off the credit note names no template.
	if template and frappe.db.get_value(_VAT_TEMPLATE_DOCTYPE, template, "disabled") != 0:
		template = None
	return vat_from_invoice_rows(template, rows)


def _give_back_item() -> GiveBackItem:
	"""The fixed promotion give-back Item and its stock UOM (OD-11 Hybrid, RT-1340). ⏳ BENCH-VALIDATION.

	Read only when a returned line carries a give-back; a missing, disabled or stock Item raises
	:class:`GiveBackItemNotConfigured`, which the build maps to ``failed_transient``.
	"""
	row = frappe.db.get_value("Item", GIVE_BACK_ITEM_CODE, GIVE_BACK_ITEM_FIELDS, as_dict=True)
	return resolve_give_back_item(row)


def _give_back_item_not_compared() -> GiveBackItem:
	"""The give-back Item for the RT-378 replay rebuild: only its fixed code is compared (``uom`` is
	exempt), so an already-posted return stays verifiable after the Item is disabled or changed."""
	return GiveBackItem(item_code=GIVE_BACK_ITEM_CODE, uom="")


def _link_to_original(kind: str, doc_payload: dict, original: dict) -> dict:
	"""Mirror/link a void (whole sale) or a partial return (by rt_line_ref) onto its original invoice.

	RT-378 finding 2: either way the credit note lands on the original invoice's company.
	"""
	if kind == "return":
		linked = link_return_to_original(
			doc_payload,
			original_update_stock=original["update_stock"],
			original_items=original["items"],
			original_customer=original["customer"],
		)
	else:
		linked = link_void_to_original(
			doc_payload,
			original_update_stock=original["update_stock"],
			original_disable_rounded_total=original["disable_rounded_total"],
			original_items=original["items"],
			original_is_pos=original["is_pos"],
			original_payments=original["payments"],
		)
	return mirror_company(linked, original["company"])


def _original_rows(name: str) -> list[dict]:
	"""The original invoice's own item rows, in order."""
	rows = frappe.get_all(
		"Sales Invoice Item",
		filters={"parent": name, "parenttype": _SALES_INVOICE},
		fields=[
			*("name", "item_code", "qty", "idx", "warehouse", "rt_line_ref", "uom", "conversion_factor"),
			*("item_tax_template", "item_tax_rate"),
		],
		order_by="idx asc",
	)
	return [dict(row) for row in rows]


def _read_original_invoice(name: str) -> dict:
	"""Read what a full void mirrors from the original SI (``stock_policy.link_void_to_original``).

	``update_stock`` (RT-48), ``disable_rounded_total`` (RT-80), ``is_pos`` and its payment rows
	``(mode_of_payment, amount, idx)`` (RT-78), and its item rows
	``(name, item_code, qty, idx, warehouse, rt_line_ref, uom)`` (RT-48; ``rt_line_ref``/``uom`` RT-16)
	and the ``customer`` a partial return credits. The
	rows are filtered by ``parent`` — the original only, never an earlier credit note's rows.

	⏳ BENCH-VALIDATION.
	"""
	flags = (
		frappe.db.get_value(
			_SALES_INVOICE,
			name,
			["update_stock", "disable_rounded_total", "is_pos", "customer", "company", "debit_to"],
			as_dict=True,
		)
		or {}
	)
	payments = frappe.get_all(
		"Sales Invoice Payment",
		filters={"parent": name, "parenttype": _SALES_INVOICE},
		fields=["mode_of_payment", "amount", "idx"],
		order_by="idx asc",
	)
	return {
		"update_stock": int(flags.get("update_stock") or 0),
		"disable_rounded_total": int(flags.get("disable_rounded_total") or 0),
		"is_pos": int(flags.get("is_pos") or 0),
		"customer": flags.get("customer"),
		"debit_to": flags.get("debit_to"),
		"company": flags.get("company"),  # RT-378: the credit note lands on the original's company
		"items": _original_rows(name),
		"payments": [dict(row) for row in payments],
	}


def _reject(
	client: PostingFeedClient,
	work_item: PostingWorkItem,
	correlation_id: str,
	kind: FailureKind,
	message: str,
) -> str:
	"""Ack a non-retryable failure with a closed-set reason (scrubbed). F-003/F-004.

	Uses the per-outcome ack key for ``permanently_rejected`` (Codex-P1).
	"""
	reason = to_rejection_reason(kind, message=message)  # scrubs the message (Gate G4)
	client.ack_outcome(
		work_item.work_item_ref,
		OutcomeAckRequest.permanently_rejected(reason, resolution_version=work_item.resolution_version),
		idempotency_key=_ack_key(work_item, "permanently_rejected"),
	)
	_log_signal(
		"posting.rejected",
		work_item,
		correlation_id,
		level="error",  # Frappe v15 drops INFO outside the dev server (RT-409 / AD-POSTING-001 D-7)
		category=reason.category,
		reason_message=reason.message,  # the same scrubbed, bounded text sent on the wire
	)
	return "permanently_rejected"


def _exception_message(exc: BaseException) -> str:
	"""A rejection message that names the check that failed: ``"<ExceptionClass>: <text>"``.

	RT-409 / AD-POSTING-001 D-7: a bare ``str(exc)`` hid which check raised (RT-380 run 3:
	``ServerScriptNotEnabled`` was unattributable). Literal messages are not passed through this.
	"""
	return f"{type(exc).__name__}: {exc}"


def _log_signal(
	event: str, work_item: PostingWorkItem, correlation_id: str, *, level: str = "info", **fields
) -> None:
	"""T090 — structured log carrying the DP2 request_id correlation; never logs secrets/payload.

	``level="error"`` is for the signals an operator must see on a production bench, where Frappe
	v15 sets ``frappe.logger()`` to ERROR (the RT-49 convention).
	"""
	getattr(frappe.logger("retail_tower_posting"), level)(
		{
			"event": event,
			"work_item_ref": work_item.work_item_ref,
			"source_system": work_item.source_system,
			"external_id": work_item.external_id,
			"request_id": correlation_id,
			**fields,
		}
	)
