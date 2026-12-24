# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""Entry point of the opening balance legs (RT-1703): routes one opening work item to its leg and turns every
outcome, including an unclassified failure, into exactly one typed ack. Pure: nothing here imports frappe.

The ledger leg can submit several documents in one run. Once one of them exists, a later refusal or failure is
never acked as "nothing posted": it is ``reconciliation_required`` on the document that exists. The same holds for
a document an earlier run left (RTV-129)."""

from __future__ import annotations

from .contracts import PostingWorkItem
from .idempotency import IdempotencyStore
from .opening_flow import (
	ACK_CATEGORY,
	OpeningErpPort,
	OpeningRefused,
	OpeningTransient,
	document_keys,
	post_opening_ledger,
	post_opening_stock,
)
from .transfer_flow import _Acker
from .transport import PostingFeedClient
from .uom import UomMap

# The two opening kinds of posting feed 1.21.0-draft, each to its leg.
_LEGS = {
	"opening_stock": post_opening_stock,
	"opening_ledger": post_opening_ledger,
}


def post_opening_work_item(
	work_item: PostingWorkItem,
	*,
	client: PostingFeedClient,
	store: IdempotencyStore,
	port: OpeningErpPort,
	uom_map: UomMap,
) -> str:
	"""Post one opening work item and ack the outcome. Returns the outcome."""
	leg = _LEGS.get(work_item.kind)
	if leg is None:
		raise ValueError(f"post_opening_work_item does not post {work_item.kind!r}")
	acker = _Acker(
		client,
		work_item,
		port,  # type: ignore[arg-type]
		lambda: [
			(doctype, d.name, d.docstatus)
			for doctype, external_id in document_keys(work_item)
			for d in port.existing_documents(doctype, work_item.source_system, external_id)
		],
	)
	try:
		return leg(work_item, acker, store, port, uom_map)
	except OpeningTransient:
		if acker.created is not None:
			# RTV-89: "try later" does not commit, and a later item's commit would save this document unreported.
			# Saved now, it is found by its key on the next run.
			port.commit()
		return acker.transient()
	except OpeningRefused as exc:
		message = f"{exc.code}: {exc.message}"
		if acker.created is not None:
			return acker.reconcile(acker.created, f"refused after a document was submitted: {message}")
		return acker.rejected(ACK_CATEGORY.get(exc.code, "validation"), message)
	except Exception as exc:
		# Terminal-outcome invariant (as the other legs): an unclassified failure never escapes to abort the page.
		message = f"{type(exc).__name__}: {exc}"
		if acker.created is not None:
			return acker.reconcile(
				acker.created, f"unexpected failure after the document was submitted: {message}"
			)
		return acker.rejected("other", f"unexpected failure before anything was posted: {message}")
