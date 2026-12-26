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
from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, Decimal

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
	"SRBNB - RT": of.AccountFacts(True, account_type="Stock Received But Not Billed"),
	"Rent - RT": of.AccountFacts(True, profit_and_loss=True),
	"Frozen - RT": of.AccountFacts(True, frozen=True),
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
		self.parties_before: dict[str, str] = {}
		self.conflict_party: str | None = None
		self.to_balance = Decimal(0)
		self.effects: dict[str, Decimal] = {}
		self.skew = Decimal(0)  # an extra Temporary Opening movement the site makes on the next submit
		self.submitted: list[dict] = []
		self.duplicate_on_submit = False
		self.ledger_override: list[of.StockRowReadBack] | None = None
		self.commits = 0
		self.quantity_decimals = 3
		self.rounding = ROUND_HALF_EVEN
		self.closed: set[tuple[str, str]] = set()
		self.foreign: str | None = None
		self.books_unreadable = False
		self.books_checks = 0
		self.unbilled_account: str | None = "SRBNB - RT"
		self.invoice_key = True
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

	def foreign_entry(self, company, source_system):
		assert (company, source_system) == ("RT Co", "retail-tower")
		self.books_checks += 1
		if self.books_unreadable:
			raise of.OpeningTransient("the empty-books check failed")
		return self.foreign

	def stock_history(self, codes, warehouse):
		return {code for code in codes if code in self.history}

	def temporary_opening_account(self, company):
		return self.to_account

	def unbilled_receipts_account(self, company):
		return self.unbilled_account

	def invoice_key_ready(self):
		return self.invoice_key

	def cost_center(self, company):
		return "Main - RT"

	def account_facts(self, accounts, company):
		return {a: _ACCOUNTS[a] for a in accounts if a in _ACCOUNTS}

	def quantity_precision(self):
		return self.quantity_decimals

	def line_values(self, lines):
		return [(Decimal(q) * Decimal(r)).quantize(Decimal("0.01"), self.rounding) for q, r in lines]

	def check_posting_date(self, doctype, company, posting_date):
		if (doctype, posting_date) in self.closed:
			raise of.OpeningRefused("closed_period", f"{posting_date} is closed")

	def check_bill_numbers(self, company, bills):
		self.bills = bills

	def ensure_parties(self, company, parties):
		self.parties_before = before = dict(self.parties)
		for _doctype, ref, name in parties:
			if name == self.conflict_party or self.parties.get(name, ref) != ref:
				self.parties = before
				raise of.OpeningRefused("party_conflict", f"{name} belongs to another")
			self.parties[name] = ref
		return [name for _, _, name in parties]

	def undo_parties(self):
		self.parties = self.parties_before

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

	def _weighed(self, quantity, rate):
		return _item(
			stock_wire(),
			lambda w: w["openingStock"]["lines"][0].update(quantity=quantity, valuationRate=rate),
		)

	def test_weighed_goods_post_when_the_site_rounds_as_retail_tower_does(self) -> None:
		assert _run(_Port(), self._weighed("0.345", "1.00"))[0] == "posted"

	def test_a_site_that_rounds_otherwise_is_refused_only_where_it_matters(self) -> None:
		port = _Port()
		port.rounding = ROUND_HALF_UP
		_, client, _ = _run(port, self._weighed("0.345", "1.00"))  # 0.34 for us, 0.35 there
		assert _rejected_code(client) == "stock_value_rounding" and not port.submitted
		assert _run(port, self._weighed("0.335", "1.00"))[0] == "posted"

	def test_a_quantity_the_site_would_cut_is_refused(self) -> None:
		port = _Port()
		_, client, _ = _run(port, self._weighed("0.1234", "1.00"))
		assert _rejected_code(client) == "quantity_precision" and not port.submitted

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
		# ERPNext hides `user_remark`; `remark` is what the form and the ledger show (RTV-139).
		assert je["custom_remark"] == 1 and je["remark"].startswith("Opening balances signed by ")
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
		submit = port.submit

		def refused_at_the_payable(payload):
			if payload["doctype"] == of.PURCHASE_INVOICE:
				raise of.OpeningRefused("invalid_shape", "a site rule")
			return submit(payload)

		port.submit = refused_at_the_payable  # type: ignore[method-assign]
		outcome, client, _ = _run(port, _item(ledger_wire()))
		assert outcome == "reconciliation_required"  # a document exists: never acked as nothing posted
		assert "a site rule" in client.last["reason"]["message"]
		assert [p["doctype"] for p in port.submitted[1:]] == [of.SALES_INVOICE]
		port.submit = submit  # type: ignore[method-assign]
		outcome, _, _ = _run(port, _item(ledger_wire()))
		assert outcome == "posted"
		assert [p["doctype"] for p in port.submitted[1:]] == [
			of.SALES_INVOICE,
			of.PURCHASE_INVOICE,
			of.JOURNAL_ENTRY,
		]
		assert port.to_balance == 0

	@pytest.mark.parametrize(
		"error", [of.OpeningRefused("other", "a site rule"), RuntimeError("a site rule")]
	)
	def test_a_refused_first_document_leaves_no_new_party(self, error) -> None:
		port = _posted_stock()

		def refused(_payload):
			raise error

		port.submit = refused  # type: ignore[method-assign]
		outcome, _, _ = _run(port, _item(ledger_wire()))
		assert outcome == "permanently_rejected" and not port.parties

	def test_a_taken_name_stops_the_batch_before_any_document_or_party(self) -> None:
		port = _posted_stock()
		port.conflict_party = "Party P1"  # the payable's, so the receivable's customer comes first
		_, client, _ = _run(port, _item(ledger_wire()))
		assert _rejected_code(client) == "party_conflict"
		assert len(port.submitted) == 1 and not port.parties

	def test_two_new_customers_of_one_name_are_refused_before_any_document(self) -> None:
		def add(wire):
			ledger = wire["openingLedger"]
			(row,) = ledger["receivables"]
			half = {**row, "outstandingAmount": str(Decimal(row["outstandingAmount"]) / 2)}
			other = {**half, "rowRef": f"{row['rowRef'][:-1]}f", "partyRef": f"{row['partyRef'][:-1]}f"}
			ledger["receivables"] = [half, other]

		port = _posted_stock()
		_, client, _ = _run(port, _item(ledger_wire(), add))
		assert _rejected_code(client) == "party_conflict"
		assert len(port.submitted) == 1 and not port.parties

	@pytest.mark.parametrize("closed", [(of.SALES_INVOICE, "2026-11-20"), (of.JOURNAL_ENTRY, "2027-01-01")])
	def test_a_closed_day_stops_the_batch_before_any_document_or_party(self, closed) -> None:
		port = _posted_stock()
		port.closed = {closed}
		_, client, _ = _run(port, _item(ledger_wire()))
		assert _rejected_code(client) == "closed_period"
		assert client.last["reason"]["category"] == "closed_period"
		assert len(port.submitted) == 1 and not port.parties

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
			("Rent - RT", "account_not_allowed"),
			("Frozen - RT", "account_not_allowed"),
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


# ---------------------------------------------------------------------------------------------
# requireEmptyBooks (RTV-92)
# ---------------------------------------------------------------------------------------------


def _older_purchases(wire: dict) -> None:
	"""RTV-127: the payable is what is left of a Retail Tower invoice, and 50 was received and not billed."""
	body = wire["openingLedger"]
	body["payables"][0]["purchaseInvoiceRef"] = "INV-7"
	body["receivedNotBilled"] = "50.00"
	body["journalLines"][1]["credit"] = "1550"


class TestOlderPurchases:
	def test_the_bill_carries_the_invoice_key_and_the_journal_the_unbilled_receipts(self) -> None:
		port = _posted_stock()
		outcome, _, _ = _run(port, _item(ledger_wire(), _older_purchases))
		assert outcome == "posted"
		_si, pi, je = port.submitted[1:]
		assert pi["rt_invoice_external_id"] == "supplier_invoice:INV-7"
		assert pi["rt_external_id"].endswith("#payable:P1")
		unbilled = [r for r in je["accounts"] if r["account"] == "SRBNB - RT"]
		assert [(r["debit_in_account_currency"], r["credit_in_account_currency"]) for r in unbilled] == [
			("0", "50.00")
		]

	def test_a_second_run_finds_every_document(self) -> None:
		port = _posted_stock()
		_run(port, _item(ledger_wire(), _older_purchases))
		written = len(port.submitted)
		assert _run(port, _item(ledger_wire(), _older_purchases))[0] == "posted"
		assert len(port.submitted) == written

	def test_waits_while_the_site_has_no_field_for_the_key(self) -> None:
		port = _posted_stock()
		port.invoice_key = False
		assert _run(port, _item(ledger_wire(), _older_purchases))[0] == "failed_transient"
		assert len(port.submitted) == 1

	def test_without_the_account_nothing_is_written(self) -> None:
		port = _posted_stock()
		port.unbilled_account = None
		_, client, _ = _run(port, _item(ledger_wire(), _older_purchases))
		assert _rejected_code(client) == "unmapped_account"
		assert len(port.submitted) == 1


def _dated(wire: dict) -> c.PostingWorkItem:
	"""The item of a business with a books start date."""
	body = "openingStock" if wire["kind"] == "opening_stock" else "openingLedger"
	return _item(wire, lambda w: w[body].update(requireEmptyBooks=True))


class TestEmptyBooks:
	def test_empty_books_let_the_whole_opening_in(self) -> None:
		port = _Port()
		assert [_run(port, _dated(w))[0] for w in (stock_wire(), ledger_wire())] == ["posted", "posted"]
		assert port.books_checks == 2

	def test_a_foreign_document_stops_every_part_by_name_and_all_post_after_it_is_gone(self) -> None:
		port = _Port()
		port.foreign = "Journal Entry ACC-JV-1"
		_, client, _ = _run(port, _dated(stock_wire()))
		assert _rejected_code(client) == "books_not_empty" and not port.submitted
		assert "Journal Entry ACC-JV-1" in client.last["reason"]["message"]
		assert client.last["reason"]["category"] == "validation"
		port.foreign = None
		_run(port, _dated(stock_wire()))
		port.foreign = "Sales Invoice SINV-1"
		port.to_balance += 7  # the foreign document also moved Temporary Opening: it is named all the same
		before = (len(port.submitted), dict(port.parties))
		_, client, _ = _run(port, _dated(ledger_wire()))
		assert _rejected_code(client) == "books_not_empty"
		assert (len(port.submitted), port.parties) == before
		port.foreign = None
		port.to_balance -= 7
		assert _run(port, _dated(ledger_wire()))[0] == "posted"

	def test_a_check_that_fails_is_try_later_never_a_pass(self) -> None:
		port = _Port()
		port.books_unreadable = True
		assert _run(port, _dated(stock_wire()))[0] == "failed_transient" and not port.submitted
		port.books_unreadable = False
		_run(port, _dated(stock_wire()))
		port.books_unreadable = True
		assert _run(port, _dated(ledger_wire()))[0] == "failed_transient" and len(port.submitted) == 1

	def test_an_opening_that_is_in_is_not_checked_again(self) -> None:
		port = _Port()
		items = [_dated(stock_wire()), _dated(ledger_wire())]
		for item in items:
			_run(port, item)
		port.foreign, port.books_checks, posted = "Sales Invoice SINV-1", 0, len(port.submitted)
		assert [_run(port, item)[0] for item in items] == ["posted", "posted"]
		assert (port.books_checks, len(port.submitted)) == (0, posted)

	def test_a_ledger_that_stopped_halfway_is_never_reported_as_not_posted(self) -> None:
		port = _Port()
		_run(port, _dated(stock_wire()))
		_run(port, _dated(ledger_wire()))
		journal = next(k for k in port.docs if k[0] == of.JOURNAL_ENTRY)
		del port.docs[journal]
		port.foreign = "Sales Invoice SINV-1"
		outcome, client, _ = _run(port, _dated(ledger_wire()))
		assert outcome == "reconciliation_required"
		assert "books_not_empty" in client.last["reason"]["message"]

	def test_without_the_field_nothing_is_checked(self) -> None:
		port = _Port()
		port.foreign = "Sales Invoice SINV-1"
		assert [_run(port, _item(w))[0] for w in (stock_wire(), ledger_wire())] == ["posted", "posted"]
		assert port.books_checks == 0

	@pytest.mark.parametrize("value", [False, None, "true", 1])
	@pytest.mark.parametrize("wire", [stock_wire, ledger_wire])
	def test_any_other_value_is_malformed(self, wire, value) -> None:
		body = "openingStock" if wire is stock_wire else "openingLedger"
		with pytest.raises(ValueError, match="requireEmptyBooks"):
			_item(wire(), lambda w: w[body].update(requireEmptyBooks=value))
