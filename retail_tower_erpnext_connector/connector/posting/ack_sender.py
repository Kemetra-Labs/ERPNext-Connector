# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-129 — how the count, transfer, purchase and opening legs send an ack.

An ack Backend-Core did not confirm says nothing about the document. It used to reach the leg's catch-all, which
answered ``reconciliation_required`` (or "nothing was posted") for a correct document, and that answer is final. Now:

- the same answer is sent once more under the same key, so one lost reply does not cost a retry;
- if that is lost too, this run only asks for the item to be offered again. The next run finds the document by its
  provenance key, reads it back and answers again: nothing is submitted twice;
- "nothing was posted" is said only after a lookup that finds no document. The next run may be refused, or fail,
  before its leg has looked.

Pure: nothing here imports frappe.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from ..auth_circuit import AuthCircuitOpen, AuthRefused
from .contracts import ErpnextDocumentRef, OutcomeAckRequest, PostingWorkItem
from .transport import PostingFeedClient, ack_unconfirmed

# Looks up the documents that carry the work item's provenance key: (DocType, name, docstatus) of each.
FindDocuments = Callable[[], Iterable[tuple[str, str, int]]]


class AckSender:
	"""Sends the acks of one work item in one run. The base of each leg's ``_Acker``."""

	# The errors of a leg after which nothing may be said about the item in this run.
	ends_the_run: tuple[type[Exception], ...] = ()

	def __init__(
		self, client: PostingFeedClient, work_item: PostingWorkItem, find_documents: FindDocuments
	) -> None:
		self._client, self._item, self._find_documents = client, work_item, find_documents
		self._stopped: Exception | None = None

	def transient(self) -> str:
		raise NotImplementedError

	def reconcile(self, ref: ErpnextDocumentRef, message: str) -> str:
		raise NotImplementedError

	def _unless_unposted(self, message: str) -> str | None:
		"""The outcome sent in place of "nothing was posted", or ``None`` when no document of this item exists.

		Every port rolls a failed submit back, so what is found here is committed."""
		try:
			found = list(self._find_documents())
		except self.ends_the_run:
			raise
		except Exception:
			return self.transient()  # unknown: never a guess
		if not found:
			return None
		posted = next(((doctype, name) for doctype, name, docstatus in found if docstatus != 0), None)
		if posted is None:
			return self.transient()  # only a Draft: ERPNext may still be submitting it
		ref = ErpnextDocumentRef(doctype=posted[0], name=posted[1])
		return self.reconcile(ref, f"{ref.name} exists from an earlier attempt; this attempt: {message}")

	def _deliver(self, ack: OutcomeAckRequest, outcome: str, key: str) -> str:
		if self._stopped is not None:
			# "Offer it again" was not taken either. The leg's catch-all must not send a final answer instead.
			raise self._stopped
		for repeated in (False, True):
			try:
				self._client.ack_outcome(self._item.work_item_ref, ack, idempotency_key=key)
				return outcome
			except Exception as exc:
				if outcome == "failed_transient":
					# No answer: the run ends and the item stays waiting. A 409: Backend-Core did store the first
					# answer and only its reply was lost; the worker isolates it.
					self._stopped = exc
					raise
				if not ack_unconfirmed(exc):
					raise
				if repeated or isinstance(exc, AuthRefused | AuthCircuitOpen):
					break  # a refused credential is refused again: do not press it
		return self.transient()
