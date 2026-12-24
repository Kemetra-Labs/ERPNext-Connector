# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""Entry point of the purchase legs (RT-1692): routes one purchase work item to its leg and turns every outcome,
including an unclassified failure, into exactly one typed ack. Pure: nothing here imports frappe."""

from __future__ import annotations

from .contracts import PostingWorkItem
from .idempotency import IdempotencyStore
from .purchase_flow import (
	_ACK_CATEGORY,
	PURCHASE_RECEIPT,
	PurchaseErpPort,
	PurchaseRefused,
	PurchaseTransient,
	post_receipt,
)
from .purchase_invoice_flow import PURCHASE_INVOICE, post_invoice
from .purchase_return_flow import post_return
from .supplier_payment_flow import post_payment
from .transfer_flow import _Acker
from .transport import PostingFeedClient
from .uom import UomMap

# The four purchase kinds of posting feed 1.19.0-draft, each to its leg.
_LEGS = {
	"purchase_receipt": post_receipt,
	"purchase_invoice": post_invoice,
	"supplier_payment": post_payment,
	"purchase_return": post_return,
}
# The DocTypes each kind posts under its own key. A payment is not here: its leg already looks the key up before it
# can refuse, and never refuses while that is unknown.
_DOCTYPES = {
	"purchase_receipt": (PURCHASE_RECEIPT,),
	"purchase_invoice": (PURCHASE_INVOICE,),
	"purchase_return": (PURCHASE_RECEIPT, PURCHASE_INVOICE),
}


def post_purchase_work_item(
	work_item: PostingWorkItem,
	*,
	client: PostingFeedClient,
	store: IdempotencyStore,
	port: PurchaseErpPort,
	site_tz: str,
	uom_map: UomMap,
) -> str:
	"""Post one purchase work item and ack the outcome. Returns the outcome."""
	leg = _LEGS.get(work_item.kind)
	if leg is None:
		raise ValueError(f"post_purchase_work_item does not post {work_item.kind!r} in this build")
	key = (work_item.source_system, work_item.external_id)
	acker = _Acker(
		client,
		work_item,
		port,  # type: ignore[arg-type]
		lambda: [
			(doctype, d.name, d.docstatus)
			for doctype in _DOCTYPES.get(work_item.kind, ())
			for d in port.existing_documents(doctype, *key)
		],
	)
	try:
		return leg(work_item, acker, store, port, (site_tz, uom_map))  # type: ignore[arg-type]
	except PurchaseTransient:
		return acker.transient()
	except PurchaseRefused as exc:
		return acker.rejected(_ACK_CATEGORY.get(exc.code, "validation"), f"{exc.code}: {exc.message}")
	except Exception as exc:
		# Terminal-outcome invariant (as the other legs): an unclassified failure never escapes to abort the page.
		message = f"{type(exc).__name__}: {exc}"
		if acker.created is not None:
			return acker.reconcile(
				acker.created, f"unexpected failure after the document was submitted: {message}"
			)
		return acker.rejected("other", f"unexpected failure before anything was posted: {message}")
