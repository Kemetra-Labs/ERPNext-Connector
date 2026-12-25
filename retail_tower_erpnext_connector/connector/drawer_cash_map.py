# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""The drawer cash account map (RTV-111): which ERPNext account takes the other side of each drawer cash fact.

Pure rules over the Connector Settings rows ``{reason, account, cost_center}``. The same check runs when an operator
saves the rows and again at posting, because an account can change in between. The map is apart from the sales maps on
purpose: a bad row here refuses drawer cash items only (``unmapped_account``) and never stops a posting tick.

There is no default account. The feed carries the till's reason; the account names live only here:

  - ``bank_drop`` and ``float_top_up`` share the row ``safe_deposits``. The till's ``bank_drop`` means "to the safe or
    the bank", so it goes to a balance sheet account that finance clears when the bank confirms. A Bank account is
    refused for every reason: cash in the safe would show as bank money, and be counted again on the real deposit;
  - ``petty_expense`` and ``over_short`` are a cost or an income, so they need a profit and loss account;
  - every profit and loss account needs a cost centre, on the row or as the Company's default, as ERPNext requires.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

# The rows of the map. Kept equal to the options of "RT Drawer Cash Account Row".reason (tested).
MAP_KEYS = ("safe_deposits", "petty_expense", "other", "over_short")
_KEY_OF_REASON = {
	"bank_drop": "safe_deposits",
	"float_top_up": "safe_deposits",
	"petty_expense": "petty_expense",
	"other": "other",
}
_BALANCE_SHEET = "Balance Sheet"
_PROFIT_AND_LOSS = "Profit and Loss"
_REPORT_OF_KEY = {
	"safe_deposits": _BALANCE_SHEET,
	"petty_expense": _PROFIT_AND_LOSS,
	"over_short": _PROFIT_AND_LOSS,
}
# Account types that only ERPNext's own documents may move, or that would misstate the cash (see above).
_FORBIDDEN_TYPES = {
	"Bank": "a Bank account",
	"Receivable": "a customer account",
	"Payable": "a supplier account",
	"Tax": "a tax account",
	"Stock": "a stock account",
	"Stock Adjustment": "a stock account",
	"Stock Received But Not Billed": "a stock account",
	"Stock Delivered But Not Billed": "a stock account",
	"Asset Received But Not Billed": "an account of goods not billed yet",
	"Service Received But Not Billed": "an account of services not billed yet",
	"Depreciation": "a depreciation account, which takes no cash entry in ERPNext",
	"Capital Work in Progress": "an account of assets under construction",
	"Temporary": "the Temporary Opening account, which must stay at zero",
}


class DrawerCashMapError(Exception):
	"""A row is incomplete, unknown or there twice: the map as a whole can't be read."""


@dataclass(frozen=True)
class DrawerAccount:
	"""One row of the map."""

	key: str
	account: str
	cost_center: str | None = None


@dataclass(frozen=True)
class DrawerAccountFacts:
	"""What ERPNext holds about one row's Account of the Company, and whether the row's own cost centre (when it names
	one) is an enabled cost centre of that Company, not a group."""

	report_type: str
	account_type: str
	currency: str
	is_group: bool = False
	disabled: bool = False
	cost_center_ok: bool = True


@dataclass(frozen=True)
class DrawerCompany:
	"""What the check needs to know about the Company. ``cash_account`` is None while no cash mode is mapped.
	``default_cost_center`` is None when there is none, and also when it can't take an entry
	(``default_cost_center_ok`` is False then)."""

	name: str
	currency: str
	cash_account: str | None
	default_cost_center: str | None
	default_cost_center_ok: bool = True


def map_key(fact: str, reason_code: str | None) -> str:
	"""The row a drawer cash fact posts through."""
	return "over_short" if fact == "variance" else _KEY_OF_REASON[str(reason_code)]


def _text(row: Mapping, field: str) -> str:
	return str(row.get(field) or "").strip()


def parse_drawer_cash_map(rows: Iterable[Mapping] | None) -> dict[str, DrawerAccount]:
	"""The rows by key; :class:`DrawerCashMapError` on an incomplete, unknown or duplicate row."""
	out: dict[str, DrawerAccount] = {}
	for row in rows or []:
		key, account = _text(row, "reason"), _text(row, "account")
		if not key or not account:
			raise DrawerCashMapError(
				f"a drawer cash account row is incomplete: reason={key!r}, account={account!r}"
			)
		if key not in MAP_KEYS:
			raise DrawerCashMapError(f"unknown drawer cash reason {key!r}; allowed: {', '.join(MAP_KEYS)}")
		if key in out:
			raise DrawerCashMapError(f"drawer cash reason {key!r} has more than one account row")
		out[key] = DrawerAccount(key, account, _text(row, "cost_center") or None)
	return out


def account_problem(
	row: DrawerAccount, facts: DrawerAccountFacts | None, company: DrawerCompany
) -> str | None:
	"""Why this row can't take drawer cash, or None when it can. ``facts`` is None for an account that the Company
	does not have."""
	where = f"the account {row.account!r} for {row.key!r}"
	if facts is None:
		return f"{where} does not exist in Company {company.name!r}"
	if facts.is_group or facts.disabled:
		return f"{where} is {'a group' if facts.is_group else 'disabled'}"
	if company.cash_account is not None and row.account == company.cash_account:
		return f"{where} is the Cash account itself"
	if facts.account_type in _FORBIDDEN_TYPES:
		return f"{where} is {_FORBIDDEN_TYPES[facts.account_type]}"
	if facts.currency != company.currency:
		return f"{where} is in {facts.currency}, the Company posts in {company.currency}"
	wanted = _REPORT_OF_KEY.get(row.key, facts.report_type)
	if facts.report_type != wanted:
		return f"{where} must be a {wanted} account"
	return _cost_center_problem(row, facts, company, where)


def _cost_center_problem(
	row: DrawerAccount, facts: DrawerAccountFacts, company: DrawerCompany, where: str
) -> str | None:
	if not facts.cost_center_ok:
		return f"the cost centre {row.cost_center!r} for {row.key!r} is a group, split by a Cost Center Allocation, or not in Company {company.name!r}"
	if row.cost_center or company.default_cost_center:
		return None
	if not company.default_cost_center_ok:  # on any account: ERPNext fills an empty cost centre with it
		return f"{where} needs a cost centre on its row: the Company's default is a group or split by an allocation"
	if facts.report_type == _PROFIT_AND_LOSS:
		return f"{where} needs a cost centre, on the row or as the Company's default"
	return None
