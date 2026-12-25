# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-111 — the drawer cash account map: how rows are read, which accounts are refused, and the row's DocType."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from retail_tower_erpnext_connector.connector import drawer_cash_map as m
from retail_tower_erpnext_connector.connector.posting.contracts import DRAWER_CASH_REASONS

_ROW_JSON = (
	Path(m.__file__).parent / "doctype" / "rt_drawer_cash_account_row" / "rt_drawer_cash_account_row.json"
)
COMPANY = m.DrawerCompany("RT Co", "EGP", "Cash - RT", "Main - RT")
SHEET = m.DrawerAccountFacts("Balance Sheet", "", "EGP")
COST = m.DrawerAccountFacts("Profit and Loss", "", "EGP")


def _row(key: str = "petty_expense", cost_center: str | None = None) -> m.DrawerAccount:
	return m.DrawerAccount(key, "Counter - RT", cost_center)


def test_every_reason_of_the_feed_has_a_row_and_the_safe_is_shared():
	assert {m.map_key("movement", r) for r in DRAWER_CASH_REASONS} == set(m.MAP_KEYS) - {"over_short"}
	assert m.map_key("movement", "bank_drop") == m.map_key("movement", "float_top_up") == "safe_deposits"
	assert m.map_key("variance", None) == "over_short"


def test_the_settings_row_offers_exactly_the_map_keys():
	doctype = json.loads(_ROW_JSON.read_text(encoding="utf-8"))
	fields = {f["fieldname"]: f for f in doctype["fields"]}
	assert (doctype["istable"], doctype["name"]) == (1, "RT Drawer Cash Account Row")
	assert tuple(fields["reason"]["options"].split("\n")) == m.MAP_KEYS
	assert (fields["account"]["options"], fields["account"]["reqd"]) == ("Account", 1)
	assert (fields["cost_center"]["options"], fields["cost_center"].get("reqd")) == ("Cost Center", None)


def test_rows_are_read_by_key():
	rows = [
		{"reason": "other", "account": " A - RT ", "cost_center": ""},
		{"reason": "over_short", "account": "B - RT", "cost_center": "C - RT"},
	]
	assert m.parse_drawer_cash_map(rows) == {
		"other": m.DrawerAccount("other", "A - RT"),
		"over_short": m.DrawerAccount("over_short", "B - RT", "C - RT"),
	}
	assert m.parse_drawer_cash_map(None) == {}


@pytest.mark.parametrize(
	"rows, words",
	[
		([{"reason": "other", "account": None}], "incomplete"),
		([{"reason": "", "account": "A"}], "incomplete"),
		([{"reason": "bank_drop", "account": "A"}], "unknown"),
		([{"reason": "other", "account": "A"}, {"reason": "other", "account": "B"}], "more than one"),
	],
)
def test_a_row_that_cannot_be_read_is_an_error(rows, words):
	with pytest.raises(m.DrawerCashMapError, match=words):
		m.parse_drawer_cash_map(rows)


@pytest.mark.parametrize(
	"key, facts",
	[
		("safe_deposits", SHEET),
		("petty_expense", COST),
		("over_short", COST),
		("other", SHEET),
		("other", COST),
	],
)
def test_a_fitting_account_is_accepted(key, facts):
	assert m.account_problem(_row(key), facts, COMPANY) is None


@pytest.mark.parametrize("key", m.MAP_KEYS)
@pytest.mark.parametrize("account_type", sorted(m._FORBIDDEN_TYPES))
def test_bank_party_tax_and_stock_accounts_are_refused_for_every_reason(key, account_type):
	facts = replace(SHEET if key == "safe_deposits" else COST, account_type=account_type)
	assert "account" in (m.account_problem(_row(key), facts, COMPANY) or "")


@pytest.mark.parametrize(
	"key, facts, words",
	[
		("other", None, "does not exist"),
		("other", replace(SHEET, is_group=True), "a group"),
		("other", replace(SHEET, disabled=True), "disabled"),
		("other", replace(SHEET, currency="USD"), "in USD"),
		("safe_deposits", COST, "must be a Balance Sheet"),
		("petty_expense", SHEET, "must be a Profit and Loss"),
		("over_short", SHEET, "must be a Profit and Loss"),
		("other", replace(COST, cost_center_ok=False), "the cost centre"),
	],
)
def test_an_account_that_does_not_fit_is_refused(key, facts, words):
	assert words in (m.account_problem(_row(key), facts, COMPANY) or "")


def test_the_cash_account_cannot_take_its_own_other_side():
	row = m.DrawerAccount("safe_deposits", "Cash - RT")
	assert "Cash account itself" in (m.account_problem(row, SHEET, COMPANY) or "")
	# On save the cash mode may not be mapped yet; posting refuses that on its own.
	assert m.account_problem(row, SHEET, replace(COMPANY, cash_account=None)) is None


def test_where_a_cost_centre_is_needed():
	bare = replace(COMPANY, default_cost_center=None)
	assert "cost centre" in (m.account_problem(_row("other"), COST, bare) or "")
	assert m.account_problem(_row("other", "Row - RT"), COST, bare) is None
	assert m.account_problem(_row("other"), SHEET, bare) is None  # ERPNext wants none there
	bad = replace(bare, default_cost_center_ok=False)
	assert "on its row" in (m.account_problem(_row("other"), SHEET, bad) or "")
	assert m.account_problem(_row("other", "Row - RT"), SHEET, bad) is None
