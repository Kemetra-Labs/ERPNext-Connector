# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1692 — the ``supplier_payment`` leg against a fake ERP port (no frappe, no bench).

Covered: one Payment Entry (Pay) from the cash or bank account, each allocation against an invoice the Connector
posted (not posted yet is transient; cancelled, another supplier or over-allocated refuses the whole payment),
exactly-once by provenance and the Supplier debit read-back.
"""

from __future__ import annotations

import pytest

from retail_tower_erpnext_connector.connector.posting import contracts as c
from retail_tower_erpnext_connector.connector.posting import purchase_flow as pf
from retail_tower_erpnext_connector.connector.posting import purchase_posting as pp
from retail_tower_erpnext_connector.connector.posting import supplier_payment_flow as spf

from .test_purchase_contracts import INVOICE, WORK, payment_wire
from .test_purchase_flow import _CAIRO, _SUPPLIER, _UOMS, _Client, _Port, _Store

_PI1, _PI2, _PE = "ACC-PINV-2026-00003", "ACC-PINV-2026-00004", "ACC-PAY-2026-00009"


class _PaymentPort(_Port):
	def __init__(self) -> None:
		super().__init__()
		self.invoices = {
			f"supplier_invoice:{INVOICE}": [spf.PostedInvoice(_PI1, 1, _SUPPLIER, "119.70")],
			"supplier_invoice:other": [spf.PostedInvoice(_PI2, 1, _SUPPLIER, "50.00")],
		}
		self.payments: list[spf.ExistingPayment] = []
		self.payments_after_duplicate: list[spf.ExistingPayment] = []
		self.accounts = {"cash": "Cash - RT", "bank_transfer": "Bank - RT"}
		self.payable = "Creditors - RT"
		self.debit = "119.70"

	def paying_account(self, method, company):
		return self.accounts.get(method)

	def payable_account(self, company, supplier):
		return self.payable

	def posted_invoices(self, source_system, external_id):
		return list(self.invoices.get(external_id, []))

	def existing_payments(self, source_system, external_id):
		return list(self.payments)

	def submit(self, payload):
		if self.submit_error is not None:
			self.payments = self.payments_after_duplicate
			raise self.submit_error
		self.submitted.append(payload)
		return _PE

	def supplier_debit(self, name):
		return self.debit


def _payment(docstatus=1, **kw) -> spf.ExistingPayment:
	base = {
		"name": _PE,
		"docstatus": docstatus,
		"party": _SUPPLIER,
		"posting_date": "2026-12-03",
		"paid_amount": "119.70",
		"references": ((_PI1, "100.00"), (_PI2, "19.70")),
	}
	base.update(kw)
	return spf.ExistingPayment(**base)


def _item(method="bank_transfer", mutate=None):
	wire = payment_wire(method)
	if mutate:
		mutate(wire["supplierPayment"])
	return c.PostingWorkItem.from_wire(wire)


def _run(port, item=None):
	client = _Client()
	outcome = pp.post_purchase_work_item(
		item or _item(), client=client, store=_Store(), port=port, site_tz=_CAIRO, uom_map=_UOMS
	)
	return outcome, client


class TestPosting:
	@pytest.mark.parametrize("method, account", [("bank_transfer", "Bank - RT"), ("cash", "Cash - RT")])
	def test_pays_from_the_method_account_allocated_to_the_posted_invoices(self, method, account):
		port = _PaymentPort()
		outcome, client = _run(port, _item(method))
		assert outcome == "posted"
		assert client.last["documentRef"] == {"doctype": "Payment Entry", "name": _PE}
		(doc,) = port.submitted
		assert (doc["payment_type"], doc["party_type"], doc["party"]) == ("Pay", "Supplier", _SUPPLIER)
		assert (doc["paid_from"], doc["paid_to"], doc["paid_amount"]) == (account, "Creditors - RT", 119.70)
		assert doc["posting_date"] == "2026-12-03"  # the business date (recorded the day after)
		assert doc["reference_no"] == "TRX-9" and doc["reference_date"] == "2026-12-03"
		assert [(r["reference_name"], r["allocated_amount"]) for r in doc["references"]] == [
			(_PI1, 100.0),
			(_PI2, 19.70),
		]
		assert doc["received_amount"] == 119.70  # numbers: ERPNext sums the allocations itself
		assert (doc["rt_external_id"]) == f"supplier_payment:{WORK}"

	def test_without_a_reference_the_payment_ref_is_the_reference_number(self):
		def mutate(b):
			b["reference"] = None

		port = _PaymentPort()
		_run(port, _item(mutate=mutate))
		assert port.submitted[0]["reference_no"] == WORK

	def test_a_debit_that_is_not_the_amount_is_reconciled(self):
		port = _PaymentPort()
		port.debit = "100.00"
		outcome, client = _run(port)
		assert outcome == "reconciliation_required"
		assert "debited 100.00" in client.last["reason"]["message"]


class TestRefusals:
	def test_an_invoice_not_posted_yet_is_transient(self):
		port = _PaymentPort()
		port.invoices.pop("supplier_invoice:other")
		outcome, _ = _run(port)
		assert outcome == "failed_transient" and port.submitted == []

	@pytest.mark.parametrize(
		"invoice, code",
		[
			(spf.PostedInvoice(_PI2, 2, _SUPPLIER, "0"), "invoice_not_payable"),
			(spf.PostedInvoice(_PI2, 1, "Other Co", "50.00"), "invoice_not_payable"),
			(spf.PostedInvoice(_PI2, 1, _SUPPLIER, "19.69"), "over_allocated"),
		],
	)
	def test_one_bad_allocation_refuses_the_whole_payment(self, invoice, code):
		port = _PaymentPort()
		port.invoices["supplier_invoice:other"] = [invoice]
		outcome, client = _run(port)
		assert outcome == "permanently_rejected" and port.submitted == []
		assert client.last["reason"]["message"].startswith(code)

	@pytest.mark.parametrize("method", ["cash", "bank_transfer"])
	def test_a_company_without_the_paying_account_refuses(self, method):
		port = _PaymentPort()
		port.accounts = {}
		outcome, client = _run(port, _item(method))
		assert outcome == "permanently_rejected"
		assert client.last["reason"]["message"].startswith("unmapped_bucket")

	def test_a_foreign_currency_is_refused(self):
		port = _PaymentPort()
		port.currency = "USD"
		_, client = _run(port)
		assert client.last["reason"]["message"].startswith("currency_mismatch")

	def test_an_external_id_that_is_not_the_payment_key_is_refused(self):
		wire = payment_wire()
		wire["externalId"] = "supplier_payment:0192f0aa-0000-7000-8000-0000000000ff"
		_, client = _run(_PaymentPort(), c.PostingWorkItem.from_wire(wire))
		assert client.last["reason"]["message"].startswith("invalid_shape")


class TestExactlyOnce:
	def test_a_matching_payment_is_echoed_even_after_the_invoices_are_paid(self):
		port = _PaymentPort()
		port.invoices = {
			f"supplier_invoice:{INVOICE}": [spf.PostedInvoice(_PI1, 1, _SUPPLIER, "19.70")],
			"supplier_invoice:other": [spf.PostedInvoice(_PI2, 1, _SUPPLIER, "30.30")],
		}
		port.payments = [_payment()]
		outcome, _ = _run(port)
		assert outcome == "posted" and port.submitted == []

	@pytest.mark.parametrize(
		"doc, why",
		[
			(_payment(paid_amount="100.00"), "pays 100.00"),
			(_payment(references=((_PI1, "119.70"),)), "allocations differ"),
			(_payment(posting_date="2026-12-02"), "dated"),
			(_payment(2), "cancelled"),
			(_payment(0), "Draft"),
		],
	)
	def test_a_different_cancelled_or_stuck_payment_is_reconciled(self, doc, why):
		port = _PaymentPort()
		port.payments = [doc]
		outcome, client = _run(port)
		assert outcome == "reconciliation_required" and port.submitted == []
		assert why in client.last["reason"]["message"]

	def test_a_payment_in_flight_is_never_resubmitted(self):
		port = _PaymentPort()
		port.payments = [_payment(0, in_flight=True)]
		assert _run(port)[0] == "failed_transient"

	def test_a_duplicate_key_race_reclassifies_and_echoes(self):
		port = _PaymentPort()
		port.submit_error = pf.PurchaseDuplicateProvenance("unique_rt_pe_provenance")
		port.payments_after_duplicate = [_payment()]
		assert _run(port)[0] == "posted"


def test_an_existing_payment_whose_read_back_fails_is_reconciled_never_rejected_as_unposted():
	class _Unreadable(_PaymentPort):
		def supplier_debit(self, name):
			raise RuntimeError("GL read failed")

	port = _Unreadable()
	port.payments = [_payment()]
	outcome, client = _run(port)
	assert outcome == "reconciliation_required" and port.submitted == []
	assert client.last["documentRef"]["name"] == _PE


_DN = "ACC-PINV-2026-00011"
_CREDIT = "supplier_return:0192f0aa-0000-7000-8000-0000000000aa"


def _with_credit(body):
	"""119.70 off the invoices, 19.70 of it from a return's credit: 100.00 of money."""
	body["amount"] = "100.00"
	body["credits"] = [{"returnExternalId": _CREDIT, "amount": "19.70"}]


def _credit_port(left="-19.95", docstatus=1, supplier=_SUPPLIER):
	port = _PaymentPort()
	port.debit = "100.00"
	port.invoices[_CREDIT] = [spf.PostedInvoice(_DN, docstatus, supplier, left)]
	return port


class TestCredits:
	def test_credit_is_a_negative_row_of_the_same_payment(self):
		port = _credit_port()
		outcome, _ = _run(port, _item(mutate=_with_credit))
		assert outcome == "posted"
		(doc,) = port.submitted
		assert doc["paid_amount"] == 100.0
		assert [(r["reference_name"], r["allocated_amount"]) for r in doc["references"]] == [
			(_PI1, 100.0),
			(_PI2, 19.70),
			(_DN, -19.70),
		]

	@pytest.mark.parametrize(
		"port",
		[
			_credit_port(left="-19.69"),
			_credit_port(left="0"),
			_credit_port(left="19.70"),
			_credit_port(docstatus=2),
			_credit_port(supplier="Other Co"),
		],
	)
	def test_credit_that_cannot_be_used_refuses_the_whole_payment(self, port):
		outcome, client = _run(port, _item(mutate=_with_credit))
		assert outcome == "permanently_rejected" and port.submitted == []
		assert client.last["reason"]["message"].startswith("credit_not_available")

	@pytest.mark.parametrize("found", [[], [spf.PostedInvoice(_DN, 0, _SUPPLIER, "0")]])
	def test_a_return_not_posted_yet_is_transient(self, found):
		port = _credit_port()
		port.invoices[_CREDIT] = found
		assert _run(port, _item(mutate=_with_credit))[0] == "failed_transient" and port.submitted == []

	def test_a_credit_that_is_not_a_return_is_refused(self):
		def mutate(body):
			_with_credit(body)
			body["credits"][0]["returnExternalId"] = f"supplier_invoice:{INVOICE}"

		_, client = _run(_credit_port(), _item(mutate=mutate))
		assert client.last["reason"]["message"].startswith("invalid_shape")

	def test_a_replay_after_the_credit_is_used_is_echoed(self):
		port = _credit_port(left="0")
		refs = ((_PI1, "100.0"), (_PI2, "19.7"), (_DN, "-19.7"))
		port.payments = [_payment(paid_amount="100.0", references=refs)]
		assert _run(port, _item(mutate=_with_credit))[0] == "posted" and port.submitted == []

	def test_an_existing_payment_without_the_credit_is_reconciled(self):
		port = _credit_port()
		port.payments = [_payment(paid_amount="100.00")]
		outcome, client = _run(port, _item(mutate=_with_credit))
		assert (
			outcome == "reconciliation_required" and "allocations differ" in client.last["reason"]["message"]
		)

	@pytest.mark.parametrize(
		"change",
		[
			{"amount": "119.70"},  # the money and the credit together pay more than the invoices
			{"credits": []},
			{"credits": None},
			{"credits": [{"returnExternalId": _CREDIT, "amount": "0"}]},
			{"credits": [{"returnExternalId": _CREDIT, "amount": "9.85"}] * 2},
			{"credits": [{"returnExternalId": _CREDIT, "amount": "19.70", "note": "x"}]},
		],
	)
	def test_a_malformed_credit_list_does_not_parse(self, change):
		wire = payment_wire()
		_with_credit(wire["supplierPayment"])
		wire["supplierPayment"].update(change)
		with pytest.raises(ValueError):
			c.PostingWorkItem.from_wire(wire)


_CREDIT_REFS = ((_PI1, "100.00"), (_PI2, "19.70"), (_DN, "-19.70"))


class TestAPaymentErpnextHasIsNeverRefused:
	"""A refusal makes the debt payable again in Backend-Core, so it needs proof that no document exists."""

	def _changed(self, change):
		port = _credit_port()
		port.payments = [_payment(paid_amount="100.00", references=_CREDIT_REFS)]
		change(port)
		return port

	@pytest.mark.parametrize(
		"change, why",
		[
			(
				lambda p: p.invoices.update({_CREDIT: [spf.PostedInvoice(_DN, 2, _SUPPLIER, "0")]}),
				"credit_not_available",
			),
			(
				lambda p: p.invoices.update({_CREDIT: [spf.PostedInvoice(_DN, 1, "Other Co", "0")]}),
				"credit_not_available",
			),
			(
				lambda p: p.invoices.update(
					{"supplier_invoice:other": [spf.PostedInvoice(_PI2, 2, _SUPPLIER, "0")]}
				),
				"invoice_not_payable",
			),
		],
	)
	def test_what_it_paid_changed_since(self, change, why):
		port = self._changed(change)
		outcome, client = _run(port, _item(mutate=_with_credit))
		assert outcome == "reconciliation_required" and port.submitted == []
		assert client.last["documentRef"]["name"] == _PE and why in client.last["reason"]["message"]

	@pytest.mark.parametrize("refusing", ["company", "ensure_supplier"])
	def test_the_company_or_supplier_is_refused_now(self, refusing):
		def refuse(*_a):
			raise pf.PurchaseRefused("supplier_conflict", "changed")

		port = self._changed(lambda p: setattr(p, refusing, refuse))
		assert _run(port, _item(mutate=_with_credit))[0] == "reconciliation_required"

	def test_one_in_flight_stays_in_flight(self):
		port = self._changed(
			lambda p: p.invoices.update({_CREDIT: [spf.PostedInvoice(_DN, 2, _SUPPLIER, "0")]})
		)
		port.payments = [_payment(0, in_flight=True)]
		assert _run(port, _item(mutate=_with_credit))[0] == "failed_transient"

	@pytest.mark.parametrize("failing", ["indexes_ready", "existing_payments", "posted_invoices"])
	def test_a_lost_connection_is_tried_again(self, failing):
		def lost(*_a):
			raise ConnectionError("MySQL server has gone away")

		port = self._changed(lambda p: setattr(p, failing, lost))
		assert _run(port, _item(mutate=_with_credit))[0] == "failed_transient" and port.submitted == []

	@pytest.mark.parametrize(
		"existing, final",
		[
			(_payment(paid_amount="7.00"), "reconciliation_required"),
			(_payment(2), "reconciliation_required"),
			(_payment(0), "reconciliation_required"),
			(_payment(), "posted"),  # its ack failed
			(_payment(0, in_flight=True), "failed_transient"),
		],
	)
	@pytest.mark.parametrize("failures", [1, 2])
	def test_an_ack_that_fails_never_turns_into_a_refusal(self, existing, final, failures):
		port = _PaymentPort()
		port.payments = [existing]
		tried: list[str] = []

		class _Flaky(_Client):
			def ack_outcome(self, ref, ack, *, idempotency_key=None):
				tried.append(ack.outcome)
				if len(tried) <= failures:
					raise RuntimeError("unexpected ack status 502")
				return super().ack_outcome(ref, ack, idempotency_key=idempotency_key)

		try:
			pp.post_purchase_work_item(
				_item(), client=_Flaky(), store=_Store(), port=port, site_tz=_CAIRO, uom_map=_UOMS
			)
		except RuntimeError:
			pass  # not acked at all: the lease runs out and the item is offered again
		# RTV-129: the same answer once more, then "offer it again"; never another final answer for a lost one.
		assert tried[-1] == (final if failures == 1 else "failed_transient") and port.submitted == []
		assert "permanently_rejected" not in tried

	def test_a_duplicate_whose_second_lookup_fails_is_tried_again(self):
		port = _PaymentPort()
		port.submit_error = pf.PurchaseDuplicateProvenance("unique_rt_pe_provenance")
		answers = iter([[]])
		port.existing_payments = lambda *_a: next(answers)  # the second read raises
		assert _run(port)[0] == "failed_transient"
