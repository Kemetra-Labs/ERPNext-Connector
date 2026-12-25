# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-111 — the ``drawer_cash`` leg against a fake ERP port (no frappe, no bench).

Covered: both directions of a movement and of a variance, the account map, every refusal, exactly-once by provenance
(also after the settings changed), and the ledger read-back. Real ERPNext behaviour is in ``test_drawer_cash_db``.
"""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from retail_tower_erpnext_connector.connector.drawer_cash_map import DrawerAccountFacts, DrawerCompany
from retail_tower_erpnext_connector.connector.job_time_limit import JobTimeLimit
from retail_tower_erpnext_connector.connector.posting import contracts as c
from retail_tower_erpnext_connector.connector.posting import drawer_cash_flow as f
from retail_tower_erpnext_connector.connector.posting.idempotency import key_for
from retail_tower_erpnext_connector.connector.posting.transport import AckConflict

from .test_drawer_cash_contracts import MOVEMENT, SHIFT, movement_wire, variance_wire
from .test_purchase_flow import _Client, _Store

_JE = "ACC-JV-2026-00007"
_CASH, _SAFE, _PETTY, _OTHER, _OVER = "Cash - RT", "Safe - RT", "Petty - RT", "Other - RT", "Over - RT"


class _Answers(_Client):
	"""Fails with each error in turn, then takes the answer."""

	def __init__(self, errors) -> None:
		super().__init__()
		self.errors, self.sent = list(errors), []

	def ack_outcome(self, ref, ack, *, idempotency_key=None):
		self.sent.append(ack.to_wire()["outcome"])
		if self.errors:
			raise self.errors.pop(0)
		super().ack_outcome(ref, ack, idempotency_key=idempotency_key)


class _Port:
	def __init__(self) -> None:
		self.ready = self.writer = True
		self.lookup_error: Exception | None = None
		self.entries: list[f.ExistingEntry] = []
		self.entries_after_duplicate: list[f.ExistingEntry] = []
		self.site = DrawerCompany("RT Co", "EGP", _CASH, "Main - RT")
		self.rows: list[dict] = [
			{"reason": "safe_deposits", "account": _SAFE},
			{"reason": "petty_expense", "account": _PETTY, "cost_center": "Branch - RT"},
			{"reason": "other", "account": _OTHER},
			{"reason": "over_short", "account": _OVER},
		]
		self.facts = {
			_SAFE: DrawerAccountFacts("Balance Sheet", "", "EGP"),
			_PETTY: DrawerAccountFacts("Profit and Loss", "", "EGP"),
			_OTHER: DrawerAccountFacts("Balance Sheet", "", "EGP"),
			_OVER: DrawerAccountFacts("Profit and Loss", "", "EGP"),
		}
		self.submitted: list[dict] = []
		self.submit_error: Exception | None = None
		self.effect: dict[str, Decimal] | None = None
		self.effect_error: Exception | None = None
		self.commit_error: Exception | None = None
		self.undo_error: Exception | None = None
		self.logged: list[str] = []
		self.commits = self.undone = 0

	def indexes_ready(self):
		return self.ready

	def writer_ready(self):
		return self.writer

	def existing_entries(self, source_system, external_id):
		if self.lookup_error is not None:
			raise self.lookup_error
		return list(self.entries)

	def company(self, day):
		self.day = day
		return self.site

	def amount_precision(self, currency):
		return 2

	def map_rows(self):
		return self.rows

	def account_facts(self, row, company, day):
		assert day == self.day
		return self.facts.get(row.account)

	def submit(self, payload):
		if self.submit_error is not None:
			self.entries = self.entries_after_duplicate
			raise self.submit_error
		self.submitted.append(payload)
		return _JE

	def undo(self):
		self.undone += 1
		if self.undo_error is not None:
			raise self.undo_error

	def ledger_effect(self, name):
		if self.effect_error is not None:
			raise self.effect_error
		if self.effect is not None:
			return self.effect
		if self.submitted:
			return {
				r["account"]: Decimal(r["debit_in_account_currency"])
				- Decimal(r["credit_in_account_currency"])
				for r in self.submitted[-1]["accounts"]
			}
		return {row.account: row.net for row in self.entries[0].rows}

	def commit(self):
		if self.commit_error is not None:
			raise self.commit_error
		self.commits += 1

	def log_undecided(self, message):
		self.logged.append(message)


def _run(port, wire=None, store=None):
	client = _Client()
	item = c.PostingWorkItem.from_wire(wire or movement_wire())
	outcome = f.post_drawer_cash_work_item(item, client=client, store=store or _Store(), port=port)
	return outcome, client


def _entry(docstatus=1, cash=_CASH, other=_PETTY, net="-50", **kw) -> f.ExistingEntry:
	change = Decimal(net)
	base = {
		"name": _JE,
		"docstatus": docstatus,
		"posting_date": "2026-12-24",
		"rows": (f.EntryRow(cash, "EGP", change), f.EntryRow(other, "EGP", -change)),
	}
	return f.ExistingEntry(**{**base, **kw})


def _sides(doc: dict) -> list[tuple[str, str, str]]:
	return [
		(r["account"], r["debit_in_account_currency"], r["credit_in_account_currency"])
		for r in doc["accounts"]
	]


class TestPosting:
	@pytest.mark.parametrize(
		"reason, account",
		[("bank_drop", _SAFE), ("float_top_up", _SAFE), ("petty_expense", _PETTY), ("other", _OTHER)],
	)
	def test_every_reason_posts_in_both_directions(self, reason, account):
		port = _Port()
		assert _run(port, movement_wire("out", reason))[0] == "posted"
		assert _sides(port.submitted[0]) == [(_CASH, "0", "50.00"), (account, "50.00", "0")]
		port = _Port()
		assert _run(port, movement_wire("in", reason))[0] == "posted"
		assert _sides(port.submitted[0]) == [(_CASH, "50.00", "0"), (account, "0", "50.00")]

	def test_a_short_count_is_a_cost_and_an_over_count_an_income(self):
		port = _Port()
		_run(port, variance_wire("out"))
		assert _sides(port.submitted[0]) == [(_CASH, "0", "7.25"), (_OVER, "7.25", "0")]
		port = _Port()
		_run(port, variance_wire("in"))
		assert _sides(port.submitted[0]) == [(_CASH, "7.25", "0"), (_OVER, "0", "7.25")]

	def test_the_entry_and_the_ack(self):
		port, store = _Port(), _Store()
		wire = movement_wire()
		outcome, client = _run(port, wire, store)
		assert (outcome, port.commits) == ("posted", 1)
		assert client.last["documentRef"] == {"doctype": "Journal Entry", "name": _JE}
		(doc,) = port.submitted
		assert (doc["voucher_type"], doc["company"], doc["posting_date"]) == (
			"Cash Entry",
			"RT Co",
			"2026-12-24",
		)
		assert (doc["rt_source_system"], doc["rt_external_id"]) == (
			"retail-tower",
			f"drawer_cash:movement:{MOVEMENT}",
		)
		assert MOVEMENT in doc["remark"] and SHIFT in doc["remark"]
		assert "Till time 2026-12-24T22:30:00.000Z." in doc["remark"] and "wrong" not in doc["remark"]
		assert [r["cost_center"] for r in doc["accounts"]] == ["Main - RT", "Branch - RT"]
		assert store.recorded[key_for(c.PostingWorkItem.from_wire(wire))].name == _JE

	@pytest.mark.parametrize(
		"effect",
		[
			{},
			{_CASH: Decimal("-49.99"), _PETTY: Decimal("49.99")},
			{_CASH: Decimal("50"), _PETTY: Decimal("-50")},
			{_CASH: Decimal("-50"), _PETTY: Decimal("50"), "Round Off - RT": Decimal(0)},
		],
	)
	def test_a_new_entry_whose_ledger_differs_is_taken_back_and_refused(self, effect):
		port = _Port()
		port.effect = effect
		outcome, client = _run(port)
		assert outcome == "permanently_rejected"
		assert "ledger_mismatch" in client.last["reason"]["message"]
		assert (port.undone, port.commits) == (1, 0)

	@pytest.mark.parametrize("known, undone", [(False, 1), (True, 0)])
	def test_a_posting_log_that_fails_ends_the_run_without_an_answer(self, known, undone):
		"""Five times "try later" would end in a refusal of a good fact."""
		store = _Store()
		store.record_posted = lambda key, ref: (_ for _ in ()).throw(RuntimeError("lock wait"))
		port = _Port()
		port.entries = [_entry()] if known else []
		self._unanswered(port, store)
		assert (port.undone, port.commits) == (undone, 0)

	@pytest.mark.parametrize("entries", [[], [_entry()], [_entry(docstatus=2)]])
	def test_a_commit_that_fails_ends_the_run_without_an_answer(self, entries):
		port = _Port()
		port.entries, port.commit_error = entries, f.DrawerCashTransient("gone away")
		self._unanswered(port, _Store())

	@pytest.mark.parametrize("ledger", [True, False])
	def test_an_entry_that_cannot_be_taken_back_ends_the_run_without_an_answer(self, ledger):
		port, store = _Port(), _Store()
		port.undo_error = f.DrawerCashTransient("gone away")
		if ledger:
			port.effect_error = f.DrawerCashTransient("gone away")
		else:
			store.record_posted = lambda key, ref: (_ for _ in ()).throw(RuntimeError("gone away"))
		self._unanswered(port, store)

	@pytest.mark.parametrize("error", [JobTimeLimit("up"), f.DrawerCashUnanswered("gone away")])
	@pytest.mark.parametrize("where, undone", [("lookup", 0), ("submit", 0), ("effect", 1)])
	def test_a_time_limit_or_a_lost_connection_ends_the_run_without_an_answer(self, where, undone, error):
		port = _Port()
		setattr(port, f"{where}_error", error)
		self._unanswered(port, _Store(), type(error))
		assert port.undone == undone

	def _unanswered(self, port, store, error=f.DrawerCashUnanswered):
		client = _Client()
		client.ack_outcome = lambda *a, **kw: pytest.fail("an answer was sent")
		item = c.PostingWorkItem.from_wire(movement_wire())
		with pytest.raises(error):
			f.post_drawer_cash_work_item(item, client=client, store=store, port=port)

	@pytest.mark.parametrize(
		"lost, sent", [(1, ["posted"] * 2), (2, ["posted", "posted", "failed_transient"])]
	)
	def test_an_answer_that_does_not_arrive_is_repeated_and_never_a_reconciliation(self, lost, sent):
		port, store = _Port(), _Store()
		client = _Answers([TimeoutError("read timed out")] * lost)
		outcome = self._ack_with(client, port, store)
		assert (outcome, client.sent, port.commits) == (sent[-1], sent, 1)
		port.entries = [_entry()]
		assert _run(port, store=store)[0] == "posted"
		assert len(port.submitted) == 1

	@pytest.mark.parametrize(
		"errors, sent",
		[
			([JobTimeLimit("up")], ["posted"]),
			([AckConflict("409")], ["posted"]),
			([TimeoutError("x")] * 3, ["posted", "posted", "failed_transient"]),
		],
	)
	def test_the_time_limit_a_refused_answer_and_no_answer_at_all_leave_the_leg(self, errors, sent):
		client = _Answers(errors)
		with pytest.raises(type(errors[0])):
			self._ack_with(client, _Port(), _Store())
		assert client.sent == sent

	def _ack_with(self, client, port, store):
		item = c.PostingWorkItem.from_wire(movement_wire())
		return f.post_drawer_cash_work_item(item, client=client, store=store, port=port)

	@pytest.mark.parametrize("error", [RuntimeError("boom"), f.DrawerCashTransient("lost connection")])
	def test_an_entry_whose_ledger_cannot_be_read_is_taken_back_before_try_later(self, error):
		port = _Port()
		port.effect_error = error
		assert _run(port)[0] == "failed_transient"
		assert (port.undone, port.commits) == (1, 0)

	def test_an_entry_whose_date_was_corrected_says_so_and_keeps_the_time(self):
		port, wire = _Port(), movement_wire()
		wire["drawerCash"] |= {"occurredAt": "2020-01-01T08:00:00Z", "dateCorrected": True}
		assert _run(port, wire)[0] == "posted"
		remark = port.submitted[0]["remark"]
		assert (
			"2020-01-01T08:00:00Z" in remark and "clock was wrong" in remark and "dated 2026-12-24" in remark
		)

	def test_a_fact_sent_again_echoes_its_version(self):
		_, client = _run(_Port(), {**movement_wire(), "resolutionVersion": 2})
		assert client.last["resolutionVersion"] == 2

	def test_a_second_refusal_is_not_a_replay_of_the_first(self):
		keys = set()
		for version in (1, 2):
			port = _Port()
			port.rows = []
			outcome, client = _run(port, {**movement_wire(), "resolutionVersion": version})
			assert outcome == "permanently_rejected"
			keys.add(client.acks[-1][2])
		assert len(keys) == 2

	def test_cash_falls_back_to_the_cost_centre_of_the_row(self):
		port = _Port()
		port.site = replace(port.site, default_cost_center=None)
		assert _run(port)[0] == "posted"
		assert [r["cost_center"] for r in port.submitted[0]["accounts"]] == ["Branch - RT", "Branch - RT"]


class TestRefusals:
	def _reason(self, port, wire=None):
		outcome, client = _run(port, wire)
		assert outcome == "permanently_rejected"
		assert port.submitted == []
		return client.last["reason"]["category"], client.last["reason"]["message"]

	@pytest.mark.parametrize("rows", [[], [{"reason": "other", "account": _OTHER}]])
	def test_an_unmapped_reason(self, rows):
		port = _Port()
		port.rows = rows
		category, message = self._reason(port)
		assert category == "unmapped_account" and "petty_expense" in message

	def test_a_map_that_cannot_be_read(self):
		port = _Port()
		port.rows = [*port.rows, port.rows[0]]
		assert self._reason(port)[0] == "unmapped_account"

	def test_an_account_that_went_bad_after_it_was_saved(self):
		port = _Port()
		port.facts[_PETTY] = replace(port.facts[_PETTY], disabled=True)
		category, message = self._reason(port)
		assert category == "unmapped_account" and "disabled" in message

	def test_no_cash_account(self):
		port = _Port()
		port.site = replace(port.site, cash_account=None)
		assert self._reason(port)[0] == "unmapped_account"

	def test_another_currency(self):
		port = _Port()
		port.site = replace(port.site, currency="USD")
		category, message = self._reason(port)
		assert category == "validation" and message.startswith("currency_mismatch:")

	def test_an_amount_erpnext_would_round(self):
		category, message = self._reason(_Port(), movement_wire(amount="0.335"))
		assert category == "validation" and message.startswith("invalid_amount:")

	def test_trailing_zeros_are_not_extra_decimals(self):
		assert _run(_Port(), movement_wire(amount="50.0000"))[0] == "posted"

	@pytest.mark.parametrize(
		"field, value",
		[
			("externalId", f"drawer_cash:movement:{SHIFT}"),
			("externalId", f"drawer_cash:variance:{SHIFT}"),
			("sourceSystem", "pos"),
			("businessDate", "2026-13-01"),
			("businessDate", "20261224"),
		],
	)
	def test_an_envelope_that_does_not_fit_the_body(self, field, value):
		category, message = self._reason(_Port(), {**movement_wire(), field: value})
		assert category == "validation" and message.startswith("invalid_shape:")

	@pytest.mark.parametrize(
		"code, category", [("closed_period", "closed_period"), ("erpnext_refused", "validation")]
	)
	def test_a_refusal_by_erpnext(self, code, category):
		port = _Port()
		port.submit_error = f.DrawerCashRefused(code, "no")
		assert self._reason(port) == (category, f"{code}: no")


class TestTransient:
	@pytest.mark.parametrize(
		"error, outcome", [(RuntimeError("x"), "failed_transient"), (f.DrawerCashUnanswered("x"), None)]
	)
	def test_a_refusal_looks_again_first(self, error, outcome):
		"""A second look that fails is never a refusal, and a lost connection is never swallowed."""
		port, client = _Port(), _Client()
		port.rows, looks = [], iter([[], error])

		def look(*_key):
			found = next(looks)
			if isinstance(found, Exception):
				raise found
			return found

		port.existing_entries = look
		item = c.PostingWorkItem.from_wire(movement_wire())
		if outcome is None:
			with pytest.raises(f.DrawerCashUnanswered):
				f.post_drawer_cash_work_item(item, client=client, store=_Store(), port=port)
			assert client.acks == []
		else:
			assert f.post_drawer_cash_work_item(item, client=client, store=_Store(), port=port) == outcome

	@pytest.mark.parametrize("flag", ["ready", "writer"])
	def test_a_site_without_the_index_or_the_write_identity_posts_nothing(self, flag):
		port = _Port()
		setattr(port, flag, False)
		assert _run(port)[0] == "failed_transient"
		assert port.submitted == []

	@pytest.mark.parametrize("error", [RuntimeError("boom"), f.DrawerCashTransient("lock")])
	def test_a_failed_lookup_is_never_a_refusal(self, error):
		port = _Port()
		port.lookup_error, port.rows = error, []
		assert _run(port)[0] == "failed_transient"

	def test_an_unclassified_failure_is_logged_and_never_a_refusal(self):
		port = _Port()
		port.submit_error = RuntimeError("boom")
		assert _run(port)[0] == "failed_transient"
		assert port.logged == ["RuntimeError: boom"]

	def test_a_transient_submit(self):
		port = _Port()
		port.submit_error = f.DrawerCashTransient("deadlock")
		assert _run(port)[0] == "failed_transient"


class TestReplay:
	def _again(self, *entries, wire=None, port=None):
		port = port or _Port()
		port.entries = list(entries)
		outcome, client = _run(port, wire)
		assert port.submitted == []
		return outcome, client

	def test_the_same_entry_is_echoed(self):
		outcome, client = self._again(_entry())
		assert outcome == "posted" and client.last["documentRef"]["name"] == _JE

	def test_an_entry_is_found_also_while_the_index_is_absent(self):
		port = _Port()
		port.ready = False
		assert self._again(_entry(), port=port)[0] == "posted"

	def test_settings_changed_since_do_not_disturb_an_entry_that_posted(self):
		port = _Port()
		port.rows, port.writer = [], False
		port.site = replace(port.site, cash_account="New Cash - RT", currency="USD")
		assert self._again(_entry(), port=port)[0] == "posted"

	@pytest.mark.parametrize(
		"entry",
		[
			_entry(posting_date="2026-12-23"),
			_entry(net="-49"),
			_entry(net="50"),
			_entry(rows=(f.EntryRow(_CASH, "EGP", Decimal("-50")),)),
			_entry(rows=(f.EntryRow(_CASH, "USD", Decimal("-50")), f.EntryRow(_PETTY, "USD", Decimal("50")))),
			_entry(docstatus=2),
			_entry(docstatus=0, failure="Action Failed"),
		],
	)
	def test_a_different_cancelled_or_stuck_entry_is_reconciled(self, entry):
		assert self._again(entry)[0] == "reconciliation_required"

	def test_two_entries_are_reconciled(self):
		assert self._again(_entry(), _entry(name="ACC-JV-2026-00008"))[0] == "reconciliation_required"

	def test_a_cancelled_copy_beside_the_submitted_one_does_not_hide_it(self):
		assert self._again(_entry(docstatus=2, name="ACC-JV-2026-00001"), _entry())[0] == "posted"

	def test_a_draft_in_flight_is_left_alone(self):
		assert self._again(_entry(docstatus=0, in_flight=True))[0] == "failed_transient"

	def test_an_echo_is_checked_against_the_ledger_again(self):
		port = _Port()
		port.effect = {}
		assert self._again(_entry(), port=port)[0] == "reconciliation_required"

	def test_an_entry_that_exists_but_cannot_be_checked_gets_no_answer(self):
		port = _Port()
		port.entries, port.effect_error = [_entry()], f.DrawerCashTransient("lost connection")
		with pytest.raises(f.DrawerCashUnanswered):
			_run(port)
		assert port.undone == 0

	def test_an_existing_entry_is_never_refused_for_a_bad_envelope(self):
		wire = {**movement_wire(), "businessDate": "2026-13-01"}
		assert self._again(_entry(), wire=wire)[0] == "reconciliation_required"

	def test_losing_a_race_echoes_the_winner(self):
		port = _Port()
		port.submit_error = f.DrawerCashDuplicateProvenance("dup")
		port.entries_after_duplicate = [_entry()]
		assert _run(port)[0] == "posted"

	def test_a_taken_key_whose_entry_is_not_visible_yet_is_retried(self):
		port = _Port()
		port.submit_error = f.DrawerCashDuplicateProvenance("dup")
		assert _run(port)[0] == "failed_transient"
		assert "dup" in port.logged[0]


def test_only_its_own_kind():
	item = replace(c.PostingWorkItem.from_wire(movement_wire()), kind="sale_post")
	with pytest.raises(ValueError):
		f.post_drawer_cash_work_item(item, client=_Client(), store=_Store(), port=_Port())
