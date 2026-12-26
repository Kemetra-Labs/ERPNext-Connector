# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-32 — the ``stock_write_off`` leg against a fake ERP port (no frappe, no bench).

The real ERPNext behaviour is NOT proven here: that needs a bench.
"""

from __future__ import annotations

import pytest

from retail_tower_erpnext_connector.connector.health.heartbeat import advertised_work_item_kinds
from retail_tower_erpnext_connector.connector.posting import contracts as c
from retail_tower_erpnext_connector.connector.posting import transfer_flow as tf
from retail_tower_erpnext_connector.connector.posting import write_off_flow as wf
from retail_tower_erpnext_connector.connector.posting.uom import UomMap
from retail_tower_erpnext_connector.connector.posting.waiting_items import item_codes
from retail_tower_erpnext_connector.connector.write_off_account import AccountFacts, account_problem

from .test_transfer_flow import _Client, _Store

_UOMS = UomMap({"each": "Nos"})
_MOVEMENT = "0a000000-0000-7000-8000-000000000001"
_STORE = "0a000000-0000-7000-8000-000000000002"
_ITEM, _WAREHOUSE, _ACCOUNT, _DOC = "PANADOL-24", "Store A - RT", "Stock Write Off - RT", "MAT-STE-2026-00007"


def _wire(**body) -> dict:
	return {
		"workItemRef": "w-1",
		"kind": "stock_write_off",
		"sourceSystem": "retail-tower",
		"externalId": f"stock_write_off:{_MOVEMENT}",
		"payloadHash": "a" * 64,
		"businessDate": "2026-12-20",
		"resolutionVersion": 1,
		"itemCursor": "9",
		"stockWriteOff": {
			"movementRef": _MOVEMENT,
			"storeId": _STORE,
			"erpnextItemRef": {"doctype": "Item", "name": _ITEM},
			"warehouseRef": {"doctype": "Warehouse", "name": _WAREHOUSE},
			"quantity": "2.0000",
			"unit": "each",
			"postingDatetime": "2026-12-20T21:30:00.123456Z",
			**body,
		},
	}


def _existing(**kw) -> tf.ExistingTransfer:
	base = dict(
		name=_DOC,
		docstatus=1,
		purpose="Material Issue",
		add_to_transit=False,
		outgoing_stock_entry=None,
		posting_date="2026-12-20",
		posting_time="23:30:00.123456",
		rows=(tf.TransferRow(_ITEM, None, "2.0", _WAREHOUSE, ""),),
	)
	return tf.ExistingTransfer(**{**base, **kw})


class _Port:
	def __init__(self, **kw) -> None:
		self.account: str | None = _ACCOUNT
		self.account_wrong: str | None = None
		self.facts = tf.TransferItemFacts(exists=True, stock_uom="Nos")
		self.warehouse_wrong: str | None = None
		self.ready = True
		self.docs: list[tf.ExistingTransfer] = []
		self.ledger = [tf.LedgerRow(_ITEM, _WAREHOUSE, "-2", None)]
		self.submitted: list[dict] = []
		self.fail: Exception | None = None
		self.commits = 0
		for name, value in kw.items():
			setattr(self, name, value)

	def indexes_ready(self):
		return self.ready

	def company(self):
		return "RT"

	def item_facts(self, codes):
		return {code: self.facts for code in codes}

	def warehouse_problem(self, warehouse, company):
		return self.warehouse_wrong

	def write_off_account(self):
		return self.account

	def account_problem(self, account, company):
		return self.account_wrong

	def cost_center(self, company):
		return "Main - RT"

	def existing_documents(self, source_system, external_id):
		return self.docs

	def submit(self, payload):
		if self.fail:
			raise self.fail
		self.submitted.append(payload)
		return _DOC

	def read_back(self, name):
		return self.ledger

	def commit(self):
		self.commits += 1


def _run(port: _Port | None = None, wire: dict | None = None):
	port, client, store = port or _Port(), _Client(), _Store()
	outcome = wf.post_write_off_work_item(
		c.PostingWorkItem.from_wire(wire or _wire()),
		client=client,
		store=store,
		port=port,
		site_tz="Africa/Cairo",
		uom_map=_UOMS,
	)
	return outcome, port, client, store


def test_posts_one_material_issue_charged_to_the_configured_account():
	outcome, port, client, store = _run()
	assert outcome == "posted"
	(entry,) = port.submitted
	assert entry["purpose"] == entry["stock_entry_type"] == "Material Issue"
	assert (entry["posting_date"], entry["posting_time"]) == ("2026-12-20", "23:30:00.123456")
	assert entry["rt_external_id"] == f"stock_write_off:{_MOVEMENT}"
	assert entry["items"] == [
		{
			"item_code": _ITEM,
			"s_warehouse": _WAREHOUSE,
			"qty": "2.0000",
			"uom": "Nos",
			"conversion_factor": 1,
			"expense_account": _ACCOUNT,
			"cost_center": "Main - RT",
		}
	]
	assert client.last["documentRef"] == {"doctype": "Stock Entry", "name": _DOC}
	assert port.commits == 1 and store.recorded


@pytest.mark.parametrize(
	("port", "category", "code"),
	[
		(dict(account=None), "unmapped_account", "unmapped_account"),
		(dict(account_wrong="it is a group account"), "unmapped_account", "unmapped_account"),
		(dict(facts=tf.TransferItemFacts(exists=False)), "unmapped_item", "unmapped_item"),
		(
			dict(facts=tf.TransferItemFacts(True, "Nos", has_batch_no=True)),
			"validation",
			"tracked_unsupported",
		),
		(dict(facts=tf.TransferItemFacts(True, "Box")), "validation", "uom_mismatch"),
		(dict(warehouse_wrong="it is disabled"), "validation", "unmapped_bucket"),
		(dict(fail=tf.TransferRefused("closed_period", "frozen")), "closed_period", "closed_period"),
	],
)
def test_refuses_without_writing_anything(port, category, code):
	outcome, used, client, _ = _run(_Port(**port))
	assert outcome == "permanently_rejected"
	assert not used.submitted
	assert client.last["reason"]["category"] == category
	assert client.last["reason"]["message"].startswith(f"{code}: ")


@pytest.mark.parametrize("port", [dict(ready=False), dict(fail=tf.TransferTransient("lock"))])
def test_a_passing_failure_is_offered_again(port):
	assert _run(_Port(**port))[0] == "failed_transient"


def test_an_entry_that_exists_is_echoed_even_when_the_setting_is_gone():
	outcome, port, client, _ = _run(_Port(docs=[_existing()], account=None))
	assert outcome == "posted"
	assert not port.submitted
	assert client.last["documentRef"]["name"] == _DOC


@pytest.mark.parametrize(
	"port",
	[
		dict(docs=[_existing(posting_date="2026-12-19")]),
		dict(docs=[_existing(purpose="Material Receipt")]),
		dict(docs=[_existing(rows=(tf.TransferRow(_ITEM, None, "3", _WAREHOUSE, ""),))]),
		dict(docs=[_existing(docstatus=2)]),
		dict(docs=[_existing(docstatus=0, failure="boom")]),
		dict(docs=[_existing(), _existing(name="MAT-STE-2026-00008")]),
		dict(docs=[_existing()], ledger=[]),
		dict(ledger=[tf.LedgerRow(_ITEM, _WAREHOUSE, "-1", None)]),
	],
)
def test_anything_that_does_not_match_needs_a_person(port):
	outcome, used, _, _ = _run(_Port(**port))
	assert outcome == "reconciliation_required"
	assert len(used.submitted) <= (0 if port.get("docs") else 1)


def test_a_draft_being_submitted_is_left_alone():
	assert _run(_Port(docs=[_existing(docstatus=0, in_flight=True)]))[0] == "failed_transient"


def test_a_key_that_is_not_the_movements_is_refused():
	wire = {**_wire(), "externalId": "stock_write_off:other"}
	assert _run(wire=wire)[0] == "permanently_rejected"


@pytest.mark.parametrize(
	"body",
	[
		dict(quantity="-2"),
		dict(quantity="0"),
		dict(erpnextItemRef={"doctype": "Account", "name": "x"}),
		dict(reason="damaged"),
		dict(postingDatetime="yesterday"),
	],
)
def test_a_malformed_body_is_not_parsed(body):
	with pytest.raises(ValueError):
		c.PostingWorkItem.from_wire(_wire(**body))


def test_the_waiting_list_knows_its_item():
	assert item_codes(c.PostingWorkItem.from_wire(_wire())) == {_ITEM}


_LOSS = AccountFacts("RT", False, False, "Profit and Loss", "")


@pytest.mark.parametrize(
	("facts", "allowed"),
	[
		(_LOSS, True),
		(AccountFacts("RT", False, False, "Profit and Loss", "Expense Account"), True),
		(AccountFacts("RT", False, False, "Profit and Loss", "Stock Adjustment"), True),
		(None, False),
		(AccountFacts("Other", False, False, "Profit and Loss", ""), False),
		(AccountFacts("RT", True, False, "Profit and Loss", ""), False),
		(AccountFacts("RT", False, True, "Profit and Loss", ""), False),
		(AccountFacts("RT", False, False, "Balance Sheet", ""), False),
		(AccountFacts("RT", False, False, "Profit and Loss", "Tax"), False),
	],
)
def test_which_account_may_take_a_write_off(facts, allowed):
	assert (account_problem("A", facts, "RT") is None) is allowed


def test_the_heartbeat_reports_the_kind() -> None:
	# RTV-172: connector-health 1.8.0-draft lists it. Backend-Core still emits it only where it is allowed.
	assert "stock_write_off" in advertised_work_item_kinds()
