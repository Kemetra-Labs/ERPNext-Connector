# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""The ``stock_write_off`` posting leg (RTV-32; posting feed 1.27.0-draft): one hand movement that lowers stock as one
submitted ERPNext Stock Entry "Material Issue", charged to the account in Connector Settings.

Pure orchestration over an injected :class:`WriteOffErpPort` (``frappe_write_off_port`` in production). It keeps the
rules of the transfer legs, whose answers, lookup and ledger read-back it uses: the provenance key is looked up across
Draft, submitted and cancelled documents before anything is created; a failed or cancelled document is never re-posted;
and nothing is ``posted`` before the Stock Ledger shows exactly the intent. ERPNext writes the ledger and the GL itself.

A document that exists is compared on the date and time, the Item, the Warehouse and the quantity, never on the account:
a later change of the setting must not disturb an entry that already posted.
"""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import Protocol

from .contracts import ErpnextDocumentRef, PostingWorkItem, StockWriteOffPosting
from .count_flow import Decision, SiteStamp, site_stamp
from .idempotency import IdempotencyStore
from .posting_time import format_time
from .transfer_flow import (
	STOCK_ENTRY,
	ExistingTransfer,
	LedgerRow,
	TransferDuplicateProvenance,
	TransferItemFacts,
	TransferRefused,
	TransferTransient,
	_Acker,
	_record,
)
from .transport import PostingFeedClient
from .uom import UnmappedUnit, UomMap

MATERIAL_ISSUE = "Material Issue"
SOURCE_SYSTEM = "retail-tower"
# Refusal code -> the existing RejectionReason.category it is reported as; every other code is `validation`.
_ACK_CATEGORY = {
	"closed_period": "closed_period",
	"unmapped_item": "unmapped_item",
	"unmapped_account": "unmapped_account",
}


class WriteOffErpPort(Protocol):
	"""What the leg needs from the site: the transfer port's Stock Entry calls, and the settings."""

	def indexes_ready(self) -> bool: ...

	def company(self) -> str: ...

	def item_facts(self, item_codes: list[str]) -> dict[str, TransferItemFacts]: ...

	def warehouse_problem(self, warehouse: str, company: str) -> str | None: ...

	def write_off_account(self) -> str | None: ...

	def account_problem(self, account: str, company: str) -> str | None: ...

	def cost_center(self, company: str) -> str | None: ...

	def existing_documents(self, source_system: str, external_id: str) -> list[ExistingTransfer]: ...

	def submit(self, payload: dict) -> str: ...

	def read_back(self, name: str) -> list[LedgerRow]: ...

	def commit(self) -> None: ...


def shape_problem(work_item: PostingWorkItem, body: StockWriteOffPosting) -> str | None:
	if work_item.source_system != SOURCE_SYSTEM:
		return f"sourceSystem {work_item.source_system!r} is not {SOURCE_SYSTEM!r}"
	expected = f"stock_write_off:{body.movement_ref}"
	if work_item.external_id != expected:
		return f"externalId {work_item.external_id!r} is not the provenance key {expected!r}"
	return None


def document_mismatch(doc: ExistingTransfer, body: StockWriteOffPosting, stamp: SiteStamp) -> str | None:
	"""Why a submitted document is not this write-off, or ``None``."""
	if doc.posting_date != stamp.posting_date or format_time(doc.posting_time) != stamp.posting_time:
		return f"{doc.name} is stamped {doc.posting_date} {doc.posting_time}, not the frozen posting time"
	if doc.purpose != MATERIAL_ISSUE:
		return f"{doc.name} has purpose {doc.purpose!r}, not {MATERIAL_ISSUE!r}"
	rows = [(r.item_code, r.batch, r.s_warehouse, r.t_warehouse, Decimal(r.qty)) for r in doc.rows]
	if rows != [(body.item_code, None, body.warehouse, "", Decimal(body.quantity))]:
		return f"{doc.name} rows differ from the write-off"
	return None


def classify_existing(docs: list[ExistingTransfer], body: StockWriteOffPosting, stamp: SiteStamp) -> Decision:
	"""Draft-aware, fail closed: only an empty lookup lets a new document be created."""
	if not docs:
		return Decision("proceed")
	submitted = [d for d in docs if d.docstatus == 1]
	doc = (submitted or docs)[0]
	if len(submitted) > 1 or (not submitted and len(docs) > 1):
		return Decision("reconcile", doc, f"{len(docs)} documents carry this key")  # type: ignore[arg-type]
	if submitted:
		why = document_mismatch(doc, body, stamp)
		return Decision("reconcile", doc, why) if why else Decision("echo", doc)  # type: ignore[arg-type]
	if doc.docstatus == 2:
		return Decision("reconcile", doc, f"{doc.name} is cancelled; the outcome is unknown, never re-posted")  # type: ignore[arg-type]
	if doc.in_flight:
		return Decision("in_flight", doc)  # type: ignore[arg-type]
	reason = f": {doc.failure}" if doc.failure else ""
	return Decision("reconcile", doc, f"{doc.name} is a Draft that did not submit{reason}")  # type: ignore[arg-type]


def verification_problem(body: StockWriteOffPosting, ledger: list[LedgerRow]) -> str | None:
	"""The Stock Ledger shows exactly the intent: the quantity gone from the Warehouse, and nothing else."""
	moved: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
	for entry in ledger:
		moved[(entry.item_code, entry.warehouse)] += Decimal(entry.actual_qty)
	if dict(moved) == {(body.item_code, body.warehouse): -Decimal(body.quantity)}:
		return None
	shown = ", ".join(f"{item} at {warehouse} {qty}" for (item, warehouse), qty in sorted(moved.items()))
	return f"the ledger shows {shown or 'nothing'}; {body.item_code} at {body.warehouse} must lose {body.quantity}"


def _plan(
	work_item: PostingWorkItem,
	body: StockWriteOffPosting,
	port: WriteOffErpPort,
	uom_map: UomMap,
	stamp: SiteStamp,
) -> dict:
	"""The Stock Entry to write, or the reason this write-off can't be written."""
	company = port.company()
	account = port.write_off_account()
	if account is None:
		raise TransferRefused("unmapped_account", "no Write-off Account is set in Connector Settings")
	problem = port.account_problem(account, company)
	if problem:
		raise TransferRefused("unmapped_account", problem)
	facts = port.item_facts([body.item_code]).get(body.item_code)
	if facts is None or not facts.exists:
		raise TransferRefused("unmapped_item", f"Item {body.item_code!r} does not exist on this site")
	if facts.has_batch_no or facts.has_serial_no:
		raise TransferRefused("tracked_unsupported", f"Item {body.item_code!r} is Batch or serial tracked")
	try:
		uom = uom_map.resolve(body.unit)
	except UnmappedUnit:
		uom = None
	if uom is None or uom != facts.stock_uom:
		raise TransferRefused(
			"uom_mismatch",
			f"unit {body.unit!r} does not map to the stock UOM {facts.stock_uom!r} of {body.item_code!r}",
		)
	problem = port.warehouse_problem(body.warehouse, company)
	if problem:
		raise TransferRefused("unmapped_bucket", f"warehouse {body.warehouse!r}: {problem}")
	return {
		"doctype": STOCK_ENTRY,
		"stock_entry_type": MATERIAL_ISSUE,
		"purpose": MATERIAL_ISSUE,
		"company": company,
		"set_posting_time": 1,
		"posting_date": stamp.posting_date,
		"posting_time": stamp.posting_time,
		"rt_source_system": work_item.source_system,
		"rt_external_id": work_item.external_id,
		"remarks": f"Retail Tower stock write-off, movement {body.movement_ref}.",
		"items": [
			{
				"item_code": body.item_code,
				"s_warehouse": body.warehouse,
				"qty": body.quantity,
				"uom": uom,
				"conversion_factor": 1,
				"expense_account": account,
				"cost_center": port.cost_center(company),
			}
		],
	}


def post_write_off_work_item(
	work_item: PostingWorkItem,
	*,
	client: PostingFeedClient,
	store: IdempotencyStore,
	port: WriteOffErpPort,
	site_tz: str,
	uom_map: UomMap,
) -> str:
	"""Post one ``stock_write_off`` work item and ack the outcome. Returns the outcome."""
	if work_item.kind != "stock_write_off":
		raise ValueError(f"post_write_off_work_item does not post {work_item.kind!r}")
	key = (work_item.source_system, work_item.external_id)
	acker = _Acker(
		client,
		work_item,
		port,  # type: ignore[arg-type]
		lambda: [(STOCK_ENTRY, d.name, d.docstatus) for d in port.existing_documents(*key)],
	)
	try:
		return _post(work_item, acker, store, port, (site_tz, uom_map))
	except TransferTransient:
		return acker.transient()
	except TransferRefused as exc:
		return acker.rejected(_ACK_CATEGORY.get(exc.code, "validation"), f"{exc.code}: {exc.message}")
	except Exception as exc:
		# Terminal-outcome invariant (as the other legs): an unclassified failure never escapes to abort the page.
		message = f"{type(exc).__name__}: {exc}"
		if acker.created is not None:
			return acker.reconcile(
				acker.created, f"unexpected failure after the document was submitted: {message}"
			)
		return acker.rejected("other", f"unexpected failure before anything was posted: {message}")


def _post(
	work_item: PostingWorkItem,
	acker: _Acker,
	store: IdempotencyStore,
	port: WriteOffErpPort,
	env: tuple[str, UomMap],
) -> str:
	site_tz, uom_map = env
	body = work_item.stock_write_off
	assert body is not None  # parse guarantees the kind's own body
	problem = shape_problem(work_item, body)
	if problem:
		raise TransferRefused("invalid_shape", problem)
	try:
		stamp = site_stamp(body.posting_datetime, site_tz)
	except ValueError as exc:
		raise TransferRefused("invalid_shape", str(exc)) from exc
	if not port.indexes_ready():
		return acker.transient()  # the unique provenance index is absent: pause, never post unguarded
	# The lookup comes BEFORE any live-site check: a retry of an entry that already posted is echoed, never rejected
	# because the site or the setting moved on since.
	docs = port.existing_documents(work_item.source_system, work_item.external_id)
	decision = classify_existing(docs, body, stamp)
	if decision.action != "proceed":
		return _existing(work_item, acker, store, port, decision)
	try:
		name = port.submit(_plan(work_item, body, port, uom_map, stamp))
	except TransferDuplicateProvenance:
		# A race or a crash window: a document with this key exists now. Re-classify, never resubmit.
		decision = classify_existing(
			port.existing_documents(work_item.source_system, work_item.external_id), body, stamp
		)
		if decision.action == "proceed":
			return acker.transient()
		return _existing(work_item, acker, store, port, decision)
	ref = ErpnextDocumentRef(doctype=STOCK_ENTRY, name=name)
	acker.created = ref
	problem = verification_problem(body, port.read_back(name))
	if problem:
		return acker.reconcile(ref, f"verification failed: {problem}")
	_record(store, work_item, ref)
	return acker.posted(ref)


def _existing(
	work_item: PostingWorkItem,
	acker: _Acker,
	store: IdempotencyStore,
	port: WriteOffErpPort,
	decision: Decision,
) -> str:
	doc = decision.document
	assert doc is not None
	if decision.action == "in_flight":
		return acker.transient()  # never resubmit a Draft someone is already submitting
	ref = ErpnextDocumentRef(doctype=STOCK_ENTRY, name=doc.name)
	if decision.action == "reconcile":
		return acker.reconcile(ref, decision.message)
	# A matching submitted document is confirmed ONLY after the ledger is read back again (a crash before the ack).
	problem = verification_problem(work_item.stock_write_off, port.read_back(ref.name))  # type: ignore[arg-type]
	if problem:
		return acker.reconcile(ref, f"verification failed on the existing document: {problem}")
	_record(store, work_item, ref)
	return acker.posted(ref)
