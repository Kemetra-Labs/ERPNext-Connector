# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1703 — the ``opening_stock`` and ``opening_ledger`` legs against a fake ERP port (no frappe, no bench).

The fake keeps a Temporary Opening ledger: each submitted document moves it as ERPNext would (a Stock
Reconciliation credits it by the stock value, an opening Sales Invoice credits it, an opening Purchase Invoice
debits it, the Journal Entry's balancing row moves it), and it records every document under its provenance key so
a re-run finds it. Real ERPNext behaviour is proven by the bench test ``test_opening_db``.
"""

from __future__ import annotations

import copy
from decimal import Decimal

import pytest

from retail_tower_erpnext_connector.connector.posting import contracts as c
from retail_tower_erpnext_connector.connector.posting import opening_flow as of
from retail_tower_erpnext_connector.connector.posting import opening_posting as op
from retail_tower_erpnext_connector.connector.posting.purchase_flow import PurchaseItemFacts
from retail_tower_erpnext_connector.connector.posting.uom import UomMap

from .test_opening_contracts import ITEM, PART, WAREHOUSE, ledger_wire, stock_wire
from .test_purchase_flow import _Client, _Store

_UOMS = UomMap({"Nos": "Nos"})
_TO = "Temporary Opening - RT"
_ACCOUNTS = {
	"Cash - RT": of.AccountFacts(True, account_type="Cash"),
	"Capital Stock - RT": of.AccountFacts(True, account_type="Equity"),
	"Debtors - RT": of.AccountFacts(True, account_type="Receivable"),
	_TO: of.AccountFacts(True, account_type="Temporary"),
	"Group - RT": of.AccountFacts(True, is_group=True),
}


class _Port:
	def __init__(self) -> None:
		self.ready = True
		self.writer = True
		self.currency = "EGP"
		self.to_account: str | None = _TO
		self.facts = {ITEM: PurchaseItemFacts(True, "Nos")}
		self.history: set[str] = set()
		self.docs: dict[tuple[str, str], list[of.ExistingOpening]] = {}
		self.parties: dict[str, str] = {}  # party name -> party ref
		self.conflict_party: str | None = None
		self.to_balance = Decimal(0)
		self.effects: dict[str, Decimal] = {}
		self.skew = Decimal(0)  # an extra Temporary Opening movement the site makes on the next submit
		self.submitted: list[dict] = []
		self.duplicate_on_submit = False
		self.ledger_override: list[of.StockRowReadBack] | None = None
		self.commits = 0
		self._n = 0

	def indexes_ready(self):
		return self.ready

	def writer_ready(self):
		return self.writer

	def company(self):
		return "RT Co"

	def company_currency(self, company):
		return self.currency

	def amount_precision(self, currency):
		return 2

	def rate_precision(self, currency):
		return 2

	def item_facts(self, codes):
		return {k: v for k, v in self.facts.items() if k in codes}

	def warehouse_problem(self, warehouse, company):
		return None

	def stock_history(self, codes, warehouse):
		return {code for code in codes if code in self.history}

	def temporary_opening_account(self, company):
		return self.to_account

	def cost_center(self, company):
		return "Main - RT"

	def account_facts(self, accounts, company):
		return {a: _ACCOUNTS[a] for a in accounts if a in _ACCOUNTS}

	def _party(self, ref, name):
		if name == self.conflict_party:
			raise of.OpeningRefused("party_conflict", f"{name} exists unlinked")
		self.parties[name] = ref
		return name

	def ensure_customer(self, ref, name):
		return self._party(ref, name)

	def ensure_supplier(self, ref, name):
		return self._party(ref, name)

	def existing_documents(self, doctype, source_system, external_id):
		return list(self.docs.get((doctype, external_id), []))

	def balance(self, company, account):
		assert account == _TO
		return self.to_balance

	def effect(self, doctype, name, account):
		return self.effects[name]

	def submit(self, payload):
		if self.duplicate_on_submit:
			raise of.OpeningDuplicateProvenance("duplicate")
		self.submitted.append(payload)
		self._n += 1
		name = f"{payload['doctype']}-{self._n}"
		effect, signature, time = self._shape(payload)
		effect += self.skew
		self.skew = Decimal(0)
		self.to_balance += effect
		self.effects[name] = effect
		doc = of.ExistingOpening(name, 1, payload["posting_date"], time, signature)
		self.docs.setdefault((payload["doctype"], payload["rt_external_id"]), []).append(doc)
		return name

	def _shape(self, payload):
		doctype = payload["doctype"]
		if doctype == of.STOCK_RECONCILIATION:
			rows = [
				(r["item_code"], r["warehouse"], Decimal(r["qty"]), Decimal(r["valuation_rate"]))
				for r in payload["items"]
			]
			return -sum(q * v for _, _, q, v in rows), tuple(rows), payload["posting_time"]
		if doctype == of.JOURNAL_ENTRY:
			rows = [
				(
					a["account"],
					Decimal(a["debit_in_account_currency"]),
					Decimal(a["credit_in_account_currency"]),
				)
				for a in payload["accounts"]
			]
			effect = sum((d - cr for acc, d, cr in rows if acc == _TO), Decimal(0))
			return effect, tuple(rows), of.START_OF_DAY
		amount = Decimal(payload["items"][0]["rate"])
		party = payload.get("customer") or payload.get("supplier")
		sig = ((self.parties[party], payload["posting_date"], payload["due_date"], amount),)
		effect = -amount if doctype == of.SALES_INVOICE else amount
		return effect, sig, payload["posting_time"]

	def read_back_stock(self, name):
		if self.ledger_override is not None:
			return self.ledger_override
		sr = next(p for p in self.submitted if p["doctype"] == of.STOCK_RECONCILIATION)
		return [
			of.StockRowReadBack(r["item_code"], r["warehouse"], r["qty"], r["valuation_rate"])
			for r in sr["items"]
		]

	def commit(self):
		self.commits += 1


def _item(wire: dict, mutate=None) -> c.PostingWorkItem:
	wire = copy.deepcopy(wire)
	if mutate:
		mutate(wire)
	return c.PostingWorkItem.from_wire(wire)


def _run(port: _Port, item: c.PostingWorkItem, store: _Store | None = None):
	client = _Client()
	store = store or _Store()
	outcome = op.post_opening_work_item(item, client=client, store=store, port=port, uom_map=_UOMS)
	return outcome, client, store


def _rejected_code(client) -> str:
	assert client.last["outcome"] == "permanently_rejected"
	return client.last["reason"]["message"].split(":", 1)[0]


# ---------------------------------------------------------------------------------------------
# opening_stock
# ---------------------------------------------------------------------------------------------


class TestOpeningStock:
	def test_posts_one_opening_stock_reconciliation(self) -> None:
		port = _Port()
		outcome, client, store = _run(port, _item(stock_wire()))
		assert outcome == "posted" and port.commits == 1
		(payload,) = port.submitted
		assert payload["purpose"] == "Opening Stock"
		assert payload["expense_account"] == _TO
		assert (payload["posting_date"], payload["posting_time"]) == ("2027-01-01", of.START_OF_DAY)
		assert payload["items"] == [
			{
				"item_code": ITEM,
				"warehouse": WAREHOUSE,
				"qty": "40",
				"valuation_rate": "12.50",
				"allow_zero_valuation_rate": 0,
			}
		]
		assert client.last["documentRef"]["doctype"] == of.STOCK_RECONCILIATION
		assert port.to_balance == Decimal("-500")
		assert len(store.recorded) == 1

	def test_a_re_run_echoes_and_submits_nothing(self) -> None:
		port = _Port()
		_run(port, _item(stock_wire()))
		outcome, client, _ = _run(port, _item(stock_wire()))
		assert outcome == "posted" and len(port.submitted) == 1
		assert client.last["documentRef"]["name"] == "Stock Reconciliation-1"

	def test_an_existing_document_that_differs_is_reconciled(self) -> None:
		port = _Port()
		_run(port, _item(stock_wire()))
		changed = _item(stock_wire(), lambda w: w["openingStock"]["lines"][0].update(quantity="41"))
		outcome, client, _ = _run(port, changed)
		assert outcome == "reconciliation_required" and len(port.submitted) == 1
		assert "differs" in client.last["reason"]["message"]

	@pytest.mark.parametrize(
		("arrange", "code"),
		[
			(lambda p: p.history.add(ITEM), "opening_stock_not_first"),
			(lambda p: setattr(p, "to_account", None), "unmapped_account"),
			(lambda p: setattr(p, "currency", "USD"), "currency_mismatch"),
			(lambda p: p.facts.clear(), "unmapped_item"),
		],
	)
	def test_refuses_the_whole_part_before_writing(self, arrange, code) -> None:
		port = _Port()
		arrange(port)
		outcome, client, _ = _run(port, _item(stock_wire()))
		assert outcome == "permanently_rejected" and not port.submitted
		assert _rejected_code(client) == code

	def test_a_second_refusal_after_a_new_offer_is_not_a_repeat_of_the_first(self) -> None:
		port = _Port()
		port.history.add(ITEM)
		first, again, repaired = (
			_run(port, _item(stock_wire(), lambda w, c=cursor: w.update(itemCursor=c)))[1].acks[-1]
			for cursor in ("7", "7", "9")
		)
		assert first == again  # the same offer sent twice is a repeat
		assert first[1] == repaired[1] and first[2] != repaired[2]

	@pytest.mark.parametrize(("rows", "outcome"), [(100, "posted"), (101, "permanently_rejected")])
	def test_a_part_erpnext_would_post_in_the_background_is_refused(self, rows, outcome) -> None:
		def widen(wire):
			(line,) = wire["openingStock"]["lines"]
			wire["openingStock"]["lines"] = [
				{**line, "lineRef": f"L{n}", "erpnextItemRef": {"doctype": "Item", "name": f"I{n}"}}
				for n in range(rows)
			]

		port = _Port()
		port.facts = {f"I{n}": PurchaseItemFacts(True, "Nos") for n in range(rows)}
		got, client, _ = _run(port, _item(stock_wire(), widen))
		assert got == outcome
		if outcome != "posted":
			assert _rejected_code(client) == "too_many_rows" and not port.submitted

	def test_the_provenance_key_must_match_the_part(self) -> None:
		port = _Port()
		item = _item(stock_wire(), lambda w: w.update(externalId="opening_stock:other"))
		_, client, _ = _run(port, item)
		assert _rejected_code(client) == "invalid_shape" and not port.submitted

	def test_missing_indexes_pause_the_leg(self) -> None:
		port = _Port()
		port.ready = False
		outcome, _, _ = _run(port, _item(stock_wire()))
		assert outcome == "failed_transient" and not port.submitted

	def test_a_site_without_the_opening_write_identity_pauses_the_leg(self) -> None:
		port = _Port()
		port.writer = False
		outcome, _, _ = _run(port, _item(stock_wire()))
		assert outcome == "failed_transient" and not port.submitted

	def test_a_duplicate_race_with_nothing_found_is_retried(self) -> None:
		port = _Port()
		port.duplicate_on_submit = True
		outcome, _, _ = _run(port, _item(stock_wire()))
		assert outcome == "failed_transient"

	def test_a_wrong_read_back_is_reconciled(self) -> None:
		port = _Port()
		port.ledger_override = [of.StockRowReadBack(ITEM, WAREHOUSE, "40", "12.49")]
		outcome, client, store = _run(port, _item(stock_wire()))
		assert outcome == "reconciliation_required" and not store.recorded
		assert "valuation rate" in client.last["reason"]["message"]


# ---------------------------------------------------------------------------------------------
# opening_ledger
# ---------------------------------------------------------------------------------------------


def _posted_stock() -> _Port:
	port = _Port()
	assert _run(port, _item(stock_wire()))[0] == "posted"
	return port


class TestOpeningLedger:
	def test_a_site_without_the_opening_write_identity_pauses_the_ledger(self) -> None:
		port = _Port()
		port.writer = False
		outcome, _, _ = _run(port, _item(ledger_wire()))
		assert outcome == "failed_transient" and not port.submitted

	def test_waits_for_every_stock_part(self) -> None:
		port = _Port()
		outcome, _, _ = _run(port, _item(ledger_wire()))
		assert outcome == "failed_transient" and not port.submitted

	def test_a_cancelled_stock_part_is_refused(self) -> None:
		port = _Port()
		key = (of.STOCK_RECONCILIATION, f"opening_stock:{PART}")
		port.docs[key] = [of.ExistingOpening("SR-X", 2, "2027-01-01")]
		_, client, _ = _run(port, _item(ledger_wire()))
		assert _rejected_code(client) == "stock_part_cancelled"

	def test_posts_invoices_then_the_journal_and_ends_at_zero(self) -> None:
		port = _posted_stock()
		outcome, client, store = _run(port, _item(ledger_wire()))
		assert outcome == "posted"
		doctypes = [p["doctype"] for p in port.submitted[1:]]
		assert doctypes == [of.SALES_INVOICE, of.PURCHASE_INVOICE, of.JOURNAL_ENTRY]
		si, pi, je = port.submitted[1:]
		assert si["is_opening"] == "Yes" and si["items"][0]["income_account"] == _TO
		assert (si["posting_date"], si["due_date"]) == ("2026-11-20", "2026-12-20")
		assert pi["bill_no"] == "BILL-9" and pi["items"][0]["expense_account"] == _TO
		assert je["voucher_type"] == "Opening Entry" and je["is_opening"] == "Yes"
		assert je["accounts"][-1] == {
			"account": _TO,
			"debit_in_account_currency": "600",
			"credit_in_account_currency": "0",
			"cost_center": "Main - RT",
		}
		assert port.to_balance == 0
		assert client.last["documentRef"] == {"doctype": of.JOURNAL_ENTRY, "name": "Journal Entry-4"}
		assert list(store.recorded.values()) == [
			of.ErpnextDocumentRef(doctype=of.JOURNAL_ENTRY, name="Journal Entry-4")
		]

	def test_a_re_run_creates_nothing(self) -> None:
		port = _posted_stock()
		_run(port, _item(ledger_wire()))
		count = len(port.submitted)
		outcome, client, _ = _run(port, _item(ledger_wire()))
		assert outcome == "posted" and len(port.submitted) == count
		assert client.last["documentRef"]["doctype"] == of.JOURNAL_ENTRY

	def test_a_partial_run_creates_only_what_is_missing(self) -> None:
		port = _posted_stock()
		port.conflict_party = (
			"Party P1"  # the payable's supplier conflicts: the run stops after the receivable
		)
		outcome, client, _ = _run(port, _item(ledger_wire()))
		assert outcome == "reconciliation_required"  # a document exists: never acked as nothing posted
		assert "party_conflict" in client.last["reason"]["message"]
		assert [p["doctype"] for p in port.submitted[1:]] == [of.SALES_INVOICE]
		port.conflict_party = None
		outcome, _, _ = _run(port, _item(ledger_wire()))
		assert outcome == "posted"
		assert [p["doctype"] for p in port.submitted[1:]] == [
			of.SALES_INVOICE,
			of.PURCHASE_INVOICE,
			of.JOURNAL_ENTRY,
		]
		assert port.to_balance == 0

	def test_a_passing_error_halfway_saves_what_exists_before_it_answers(self) -> None:
		port = _posted_stock()
		saved = port.commits
		submit = port.submit

		def busy_at_the_payable(payload):
			if payload["doctype"] == of.PURCHASE_INVOICE:
				raise of.OpeningTransient("lock wait timeout")
			return submit(payload)

		port.submit = busy_at_the_payable  # type: ignore[method-assign]
		outcome, _, _ = _run(port, _item(ledger_wire()))
		assert outcome == "failed_transient"
		assert [p["doctype"] for p in port.submitted[1:]] == [of.SALES_INVOICE]
		assert port.commits == saved + 1  # nothing is left for a later item's commit to save unreported
		port.submit = submit  # type: ignore[method-assign]
		assert _run(port, _item(ledger_wire()))[0] == "posted"
		assert len(port.submitted) == 4 and port.to_balance == 0

	def test_a_duplicate_halfway_saves_what_exists_too(self) -> None:
		port = _posted_stock()
		saved = port.commits
		submit = port.submit

		def raced_at_the_payable(payload):
			port.duplicate_on_submit = payload["doctype"] == of.PURCHASE_INVOICE
			return submit(payload)

		port.submit = raced_at_the_payable  # type: ignore[method-assign]
		assert _run(port, _item(ledger_wire()))[0] == "failed_transient"
		assert len(port.submitted) == 2 and port.commits == saved + 1

	def test_a_journal_erpnext_would_post_in_the_background_is_refused_before_any_document(self) -> None:
		def widen(wire):
			lines = wire["openingLedger"]["journalLines"]
			template = {**lines[0], "debit": "0.01", "credit": "0"}
			lines.extend({**template, "lineRef": f"X{n}"} for n in range(50))
			lines.extend({**template, "lineRef": f"Y{n}", "debit": "0", "credit": "0.01"} for n in range(50))

		port = _posted_stock()
		_, client, _ = _run(port, _item(ledger_wire(), widen))
		assert _rejected_code(client) == "too_many_rows" and len(port.submitted) == 1

	def test_a_refusal_on_a_later_run_is_never_nothing_posted(self) -> None:
		"""The first run saved the receivable; the next one is refused. The batch did post something."""
		port = _posted_stock()
		submit = port.submit

		def busy_at_the_payable(payload):
			if payload["doctype"] == of.PURCHASE_INVOICE:
				raise of.OpeningTransient("lock wait timeout")
			return submit(payload)

		port.submit = busy_at_the_payable  # type: ignore[method-assign]
		assert _run(port, _item(ledger_wire()))[0] == "failed_transient"
		port.submit = submit  # type: ignore[method-assign]
		port.currency = "USD"
		outcome, client, _ = _run(port, _item(ledger_wire()))
		assert outcome == "reconciliation_required"
		assert client.acks[-1][1]["documentRef"]["doctype"] == of.SALES_INVOICE

	def test_a_passing_error_before_any_document_saves_nothing(self) -> None:
		port = _Port()
		assert _run(port, _item(ledger_wire()))[0] == "failed_transient"
		assert port.commits == 0

	def test_the_zero_check_refuses_before_anything_is_submitted(self) -> None:
		port = _posted_stock()
		item = _item(ledger_wire(), lambda w: w["openingLedger"]["journalLines"][0].update(debit="1001"))
		outcome, client, _ = _run(port, item)
		assert outcome == "permanently_rejected" and len(port.submitted) == 1
		assert _rejected_code(client) == "temporary_opening_not_zero"

	@pytest.mark.parametrize(
		("account", "code"),
		[
			("Debtors - RT", "control_account_in_journal"),
			(_TO, "control_account_in_journal"),
			("Group - RT", "unmapped_account"),
			("Nowhere - RT", "unmapped_account"),
		],
	)
	def test_journal_accounts_are_checked(self, account, code) -> None:
		port = _posted_stock()
		item = _item(
			ledger_wire(), lambda w: w["openingLedger"]["journalLines"][0].update(accountRef=account)
		)
		_, client, _ = _run(port, item)
		assert _rejected_code(client) == code and len(port.submitted) == 1
		category = client.last["reason"]["category"]
		assert category == ("unmapped_account" if code == "unmapped_account" else "validation")

	def test_an_invoice_after_the_cutover_is_refused(self) -> None:
		port = _posted_stock()
		item = _item(
			ledger_wire(), lambda w: w["openingLedger"]["receivables"][0].update(postingDate="2027-01-02")
		)
		_, client, _ = _run(port, item)
		assert _rejected_code(client) == "invalid_shape"

	def test_an_unexpected_effect_is_reconciled(self) -> None:
		port = _posted_stock()
		port.skew = Decimal("0.01")
		outcome, client, _ = _run(port, _item(ledger_wire()))
		assert outcome == "reconciliation_required"
		assert client.last["documentRef"]["doctype"] == of.SALES_INVOICE
		assert "Temporary Opening moved" in client.last["reason"]["message"]

	def test_a_non_zero_balance_afterwards_is_reconciled(self) -> None:
		port = _posted_stock()
		_run(port, _item(ledger_wire()))
		port.to_balance += Decimal("5")  # someone posted on Temporary Opening by hand
		outcome, client, _ = _run(port, _item(ledger_wire()))
		assert outcome == "reconciliation_required"
		assert "after the batch" in client.last["reason"]["message"]

	def test_an_unclassified_failure_is_a_terminal_ack(self) -> None:
		port = _posted_stock()
		port.balance = lambda company, account: (_ for _ in ()).throw(RuntimeError("boom"))  # type: ignore[method-assign]
		outcome, client, _ = _run(port, _item(ledger_wire()))
		assert outcome == "permanently_rejected"
		assert client.last["reason"]["category"] == "other"
