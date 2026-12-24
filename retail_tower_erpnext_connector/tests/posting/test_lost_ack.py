# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-129 — an answer Backend-Core did not confirm never becomes a different final answer (no frappe, no bench).

Every kind that acks through an ``_Acker`` runs here against a small Backend-Core that keeps the work item's state,
through the real :class:`PostingFeedClient`. The ERP fakes are the ones of each leg's own tests; here they also
remember what they submitted, so a second offer finds it by its key.
"""

from __future__ import annotations

import dataclasses
from decimal import Decimal

import pytest

from retail_tower_erpnext_connector.connector.auth_circuit import AuthCircuitOpen, AuthRefused
from retail_tower_erpnext_connector.connector.posting import count_flow as cf
from retail_tower_erpnext_connector.connector.posting import opening_posting as op
from retail_tower_erpnext_connector.connector.posting import purchase_flow as pf
from retail_tower_erpnext_connector.connector.posting import purchase_posting as pp
from retail_tower_erpnext_connector.connector.posting import transfer_flow as tf
from retail_tower_erpnext_connector.connector.posting import transport as t

from . import test_count_flow as count
from . import test_opening_flow as opening
from . import test_purchase_flow as receipt
from . import test_purchase_invoice_flow as invoice
from . import test_purchase_return_flow as purchase_return
from . import test_supplier_payment_flow as payment
from . import test_transfer_flow as transfer

_CAIRO = "Africa/Cairo"
_TERMINAL = ("posted", "verified_noop", "permanently_rejected", "reconciliation_required")
_REPLY_LOST = "reply lost"  # Backend-Core stored the answer, its reply never arrived
_NO_CONNECTION = "no connection"


class _Response:
	def __init__(self, status: int) -> None:
		self.status, self.headers, self.body = status, {}, {}


class _BackendCore:
	"""One work item's state. ``script`` says what happens to each ack in turn; after it every ack is taken."""

	def __init__(self, *script: object) -> None:
		self.script = list(script)
		self.state = "pending"
		self.document: dict | None = None
		self.reason: dict | None = None
		self.sent: list[str] = []
		self.keys: list[str] = []
		self.offers = 1

	def post(self, path, *, json, headers):
		self.sent.append(json["outcome"])
		self.keys.append(headers[t.IDEMPOTENCY_HEADER])
		what = self.script.pop(0) if self.script else None
		if what == _NO_CONNECTION:
			raise ConnectionError("connection reset by peer")
		if isinstance(what, Exception):
			raise what
		if isinstance(what, int):
			return _Response(what)
		answer = self._store(json)
		if what == _REPLY_LOST:
			raise TimeoutError("read timed out")
		return answer

	def _store(self, ack: dict) -> _Response:
		outcome, document = ack["outcome"], ack.get("documentRef")
		if self.state in _TERMINAL:
			return _Response(200 if (outcome, document) == (self.state, self.document) else 409)
		if outcome == "failed_transient":
			self.offers += 1  # offered again under a new cursor
		else:
			self.state, self.document, self.reason = outcome, document, ack.get("reason")
		return _Response(201)


class _ByKey:
	"""An ERP fake that, like the site, returns what it posted only for the provenance key it was posted under."""

	posted_key: tuple[str, str] | None = None

	def _remember(self, payload) -> None:
		self.posted_key = (payload["rt_source_system"], payload["rt_external_id"])

	def existing_documents(self, *args):
		return super().existing_documents(*args) if args[-2:] == self.posted_key else []


class _Receipts(_ByKey, receipt._Port):
	def submit(self, payload):
		name = super().submit(payload)
		self._remember(payload)
		self.docs = [receipt._existing()]
		return name


class _Invoices(_ByKey, invoice._InvoicePort):
	def existing_documents(self, doctype, *key):
		if doctype == pf.PURCHASE_RECEIPT:
			return list(self.receipts)  # the receipts this invoice bills, posted under their own keys
		return super().existing_documents(doctype, *key)

	def submit_checked(self, payload, check, settle_to=None):
		name = super().submit_checked(payload, check, settle_to)
		self._remember(payload)
		self.invoices = [invoice._doc(name, 1)]
		return name


class _Payments(payment._PaymentPort):
	def submit(self, payload):
		name = super().submit(payload)
		self.payments = [payment._payment()]
		return name


class _Transfers(_ByKey, transfer._Port):
	def __init__(self) -> None:
		super().__init__()
		self.ledger = transfer._dispatch_ledger()

	def _document(self, name):
		return transfer._existing(name=name)

	def submit(self, payload):
		name = super().submit(payload)
		self._remember(payload)
		self.docs = [self._document(name)]
		return name


class _TransferReceipts(_Transfers):
	def __init__(self) -> None:
		super().__init__()
		self.ledger = transfer._receive_ledger()

	def _document(self, name):
		return dataclasses.replace(transfer.TestReceiveIdempotencyAndVerification()._doc(), name=name)


class _Counts(_ByKey, count._Port):
	def submit(self, payload):
		name = super().submit(payload)
		self._remember(payload)
		self.docs = [count._doc(name=name)]
		return name


def _purchase(item, client, port):
	return pp.post_purchase_work_item(
		item, client=client, store=receipt._Store(), port=port, site_tz=_CAIRO, uom_map=receipt._UOMS
	)


def _transfer(item, client, port):
	return tf.post_transfer_work_item(
		item, client=client, store=transfer._Store(), port=port, site_tz=_CAIRO, uom_map=transfer._UOMS
	)


def _count(item, client, port):
	return cf.post_count_work_item(
		item, client=client, store=count._Store(), port=port, site_tz=_CAIRO, uom_map=count._UOMS
	)


def _opening(item, client, port):
	return op.post_opening_work_item(
		item, client=client, store=receipt._Store(), port=port, uom_map=opening._UOMS
	)


def _transfer_item():
	return tf.PostingWorkItem.from_wire(transfer._dispatch())


def _transfer_receipt_item():
	return tf.PostingWorkItem.from_wire(transfer._receive())


def _opening_ledger_port():
	port = opening._posted_stock()
	port.submitted.clear()
	return port


# kind -> (entry point, ERP port, work item, documents one posting makes)
_KINDS = {
	"purchase_receipt": (_purchase, _Receipts, receipt._work_item, 1),
	"purchase_invoice": (_purchase, _Invoices, invoice._item, 1),
	"supplier_payment": (_purchase, _Payments, payment._item, 1),
	"purchase_return": (_purchase, purchase_return._ReturnPort, lambda: purchase_return._item(True), 2),
	"transfer_dispatch": (_transfer, _Transfers, _transfer_item, 1),
	"transfer_receive": (_transfer, _TransferReceipts, _transfer_receipt_item, 1),
	"inventory_count": (_count, _Counts, count._item, 1),
	"opening_stock": (_opening, opening._Port, lambda: opening._item(opening.stock_wire()), 1),
	"opening_ledger": (_opening, _opening_ledger_port, lambda: opening._item(opening.ledger_wire()), 3),
}
_every_kind = pytest.mark.parametrize("kind", _KINDS)


def _run_until_settled(kind: str, core: _BackendCore, port=None, *, runs: int = 6):
	"""One run per scheduler tick, as the poller does: a run that raises leaves the item waiting for the next."""
	post, make_port, make_item, _ = _KINDS[kind]
	port = port or make_port()
	raised: list[Exception] = []
	for _tick in range(runs):
		item = dataclasses.replace(make_item(), item_cursor=str(1000 + core.offers))
		try:
			post(item, t.PostingFeedClient(core, correlation_id="r"), port)
		except Exception as exc:
			raised.append(exc)
		if core.state in _TERMINAL:
			break
	return port, raised


@_every_kind
@pytest.mark.parametrize("lost", [_NO_CONNECTION, 408, 425, 429, 500, 502, 503, 504])
def test_one_lost_answer_is_sent_once_more_in_the_same_run(kind, lost):
	core = _BackendCore(lost)
	port, raised = _run_until_settled(kind, core)
	assert core.sent == ["posted", "posted"] and len(set(core.keys)) == 1
	assert core.state == "posted" and raised == [] and core.offers == 1
	assert len(port.submitted) == _KINDS[kind][3]


@_every_kind
def test_an_answer_lost_twice_ends_as_posted_on_the_next_run_with_one_document(kind):
	core = _BackendCore(503, _NO_CONNECTION)
	port, raised = _run_until_settled(kind, core)
	assert core.sent == ["posted", "posted", "failed_transient", "posted"]
	assert core.state == "posted" and raised == []
	assert len(port.submitted) == _KINDS[kind][3]


@_every_kind
@pytest.mark.parametrize("lost_runs", [2, 3])
def test_the_answer_for_a_document_found_again_can_be_lost_too(kind, lost_runs):
	core = _BackendCore(*[503, 503, None] * lost_runs)
	port, _ = _run_until_settled(kind, core)
	assert set(core.sent) == {"posted", "failed_transient"}
	assert core.state == "posted" and len(port.submitted) == _KINDS[kind][3]


@_every_kind
def test_a_posted_answer_that_was_stored_but_whose_reply_was_lost_stays_posted(kind):
	core = _BackendCore(_REPLY_LOST)
	port, raised = _run_until_settled(kind, core)
	assert core.sent == ["posted", "posted"] and raised == []
	assert core.state == "posted" and len(port.submitted) == _KINDS[kind][3]


@_every_kind
def test_a_stored_answer_whose_replies_are_both_lost_stays_posted(kind):
	core = _BackendCore(_REPLY_LOST, _REPLY_LOST)
	port, raised = _run_until_settled(kind, core)
	# Backend-Core answers 409 to "offer it again" for a posted item: the worker isolates that, nothing is re-sent.
	assert core.sent == ["posted", "posted", "failed_transient"]
	assert [type(e) for e in raised] == [t.AckConflict]
	assert core.state == "posted" and len(port.submitted) == _KINDS[kind][3]


@_every_kind
@pytest.mark.parametrize("down", [_NO_CONNECTION, 503])
def test_while_backend_core_takes_nothing_no_final_answer_replaces_the_lost_one(kind, down):
	core = _BackendCore(down, down, down)
	post, make_port, make_item, documents = _KINDS[kind]
	port = make_port()
	with pytest.raises(ConnectionError if down == _NO_CONNECTION else t.UnexpectedAckStatus):
		post(make_item(), t.PostingFeedClient(core, correlation_id="r"), port)
	# Three calls, then the run stops.
	assert core.sent == ["posted", "posted", "failed_transient"] and core.state == "pending"
	_run_until_settled(kind, core, port)
	assert core.state == "posted" and len(port.submitted) == documents


# What can go wrong on the next run before the leg has looked for the document: the port call that fails.
_BEFORE_THE_LOOKUP = {
	"purchase_receipt": "ensure_supplier",
	"purchase_invoice": "ensure_supplier",
	"purchase_return": "ensure_supplier",
	"supplier_payment": "ensure_supplier",
	"transfer_dispatch": "company",
	"transfer_receive": "company",
	"inventory_count": "company",
	"opening_stock": "writer_ready",
	"opening_ledger": "company_currency",
}


def _lost_then_next_run(kind: str, break_port):
	"""The first run posts and both its answers are lost; the second runs on a port changed by ``break_port``."""
	core = _BackendCore(503, 503)
	port, _ = _run_until_settled(kind, core, runs=1)
	assert core.sent == ["posted", "posted", "failed_transient"]
	made = len(port.submitted)
	break_port(port)
	core.sent.clear()
	_run_until_settled(kind, core, port, runs=1)
	assert len(port.submitted) == made
	return core, port


def _failing(exc: Exception):
	def call(*_args, **_kwargs):
		raise exc

	return call


@_every_kind
def test_a_failure_before_the_lookup_never_says_nothing_was_posted(kind):
	name = _BEFORE_THE_LOOKUP[kind]
	core, _ = _lost_then_next_run(kind, lambda p: setattr(p, name, _failing(RuntimeError("boom"))))
	assert "permanently_rejected" not in core.sent
	if core.state == "reconciliation_required":
		assert core.document  # it names the document that exists
	else:
		assert core.sent == ["failed_transient"]


@_every_kind
def test_a_lookup_that_fails_never_says_nothing_was_posted(kind):
	name = "existing_payments" if kind == "supplier_payment" else "existing_documents"
	core, port = _lost_then_next_run(kind, lambda p: setattr(p, name, _failing(RuntimeError("gone away"))))
	assert core.sent == ["failed_transient"] and core.state == "pending"
	delattr(port, name)  # the database is back
	_run_until_settled(kind, core, port)
	assert core.state == "posted" and len(port.submitted) == _KINDS[kind][3]


def test_a_refusal_after_the_document_was_posted_names_the_document():
	refusal = pf.PurchaseRefused("supplier_conflict", "two suppliers carry this name")
	core, _ = _lost_then_next_run(
		"purchase_receipt", lambda p: setattr(p, "ensure_supplier", _failing(refusal))
	)
	assert core.sent == ["reconciliation_required"]
	assert core.document == {"doctype": pf.PURCHASE_RECEIPT, "name": receipt._DOC}
	assert "supplier_conflict" in core.reason["message"]


@pytest.mark.parametrize("kind", ["purchase_receipt", "transfer_dispatch", "inventory_count"])
@pytest.mark.parametrize(
	"docstatus, answer",
	[(0, "failed_transient"), (1, "reconciliation_required"), (2, "reconciliation_required")],
)
def test_what_the_lookup_finds_decides_the_answer(kind, docstatus, answer):
	"""A Draft may still be submitted by ERPNext, so it is "offer it again"; a cancelled document did exist."""

	def change(port):
		port.docs = [dataclasses.replace(port.docs[0], docstatus=docstatus)]
		setattr(port, _BEFORE_THE_LOOKUP[kind], _failing(RuntimeError("boom")))

	core, _ = _lost_then_next_run(kind, change)
	assert core.sent == [answer]


@_every_kind
def test_an_open_auth_circuit_is_not_pressed_with_a_repeat(kind):
	core = _BackendCore(AuthCircuitOpen(60.0))
	_run_until_settled(kind, core, runs=1)
	assert core.sent == ["posted", "failed_transient"]


@pytest.mark.parametrize("kind", ["transfer_dispatch", "inventory_count"])
def test_a_document_found_again_that_cannot_be_read_back_is_not_reported_as_unposted(kind):
	core, _ = _lost_then_next_run(kind, lambda p: setattr(p, "read_back", _failing(RuntimeError("boom"))))
	assert core.sent == ["reconciliation_required"] and core.document


@_every_kind
def test_a_refused_credential_stops_the_run_as_a_refused_credential(kind):
	core = _BackendCore(401, 401)
	post, make_port, make_item, _ = _KINDS[kind]
	with pytest.raises(AuthRefused):
		post(make_item(), t.PostingFeedClient(core, correlation_id="r"), make_port())
	assert core.state == "pending"


@_every_kind
def test_an_answer_backend_core_refuses_for_good_is_still_reconciled(kind):
	core = _BackendCore(400)
	_run_until_settled(kind, core)
	assert core.sent == ["posted", "reconciliation_required"]


def test_a_count_that_changed_nothing_is_offered_again_never_refused():
	port = _Counts()
	port.balances = {(count._PAIR, count._WH): Decimal(7), (count._ITEM2, count._WH): Decimal(0)}
	core = _BackendCore(503, 503)
	_run_until_settled("inventory_count", core, port)
	assert (
		core.sent == ["verified_noop", "verified_noop", "failed_transient", "verified_noop"]
		and port.submitted == []
	)


def test_a_failed_check_is_still_reconciled_when_its_answer_was_lost():
	port = _Receipts()
	port.ledger = [pf.StockLedgerRow(receipt._ITEM, receipt._WH, "11", "8.75")]
	core = _BackendCore(503, 503)
	_run_until_settled("purchase_receipt", core, port)
	assert core.sent == [*["reconciliation_required"] * 2, "failed_transient", "reconciliation_required"]
	assert len(port.submitted) == 1


def test_a_refusal_whose_answer_was_lost_is_refused_on_the_next_run():
	port = _Receipts()
	port.currency = "USD"
	core = _BackendCore(503, 503, 503)
	_run_until_settled("purchase_receipt", core, port)
	assert core.state == "permanently_rejected" and port.submitted == []
