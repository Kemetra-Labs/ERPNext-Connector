# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""What the site holds for the drawer cash account map (RTV-111): reads only.

Shared by the Connector Settings form, which refuses a row that could never post, and by the posting leg, which checks
its own row again. The rules are in ``drawer_cash_map``.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date

import frappe

from .drawer_cash_map import (
	DrawerAccount,
	DrawerAccountFacts,
	DrawerCashMapError,
	DrawerCompany,
	account_problem,
	parse_drawer_cash_map,
)

ROW_FIELDS = ("reason", "account", "cost_center")


def map_rows() -> list[dict]:
	"""The saved rows, in their order."""
	return frappe.get_all(
		"RT Drawer Cash Account Row",
		filters={"parent": "Connector Settings", "parentfield": "drawer_cash_accounts"},
		fields=list(ROW_FIELDS),
		order_by="idx asc",
	)


def saved_cash_mode() -> str | None:
	"""The Mode of Payment that the saved settings map to ``cash``."""
	return frappe.db.get_value(
		"RT Tender Mode Map Row", {"parent": "Connector Settings", "tender_method": "cash"}, "mode_of_payment"
	)


def read_company(cash_mode: str | None, day: date | None = None) -> DrawerCompany | None:
	"""The site's default Company, or None when it has none. ``cash_mode`` is the Mode of Payment mapped to ``cash``;
	``day`` is as in ``_takes_entries``."""
	name = frappe.db.get_single_value("Global Defaults", "default_company")
	if not name:
		return None
	facts = frappe.db.get_value("Company", name, ["default_currency", "cost_center"], as_dict=True)
	cash = cash_mode and frappe.db.get_value(
		"Mode of Payment Account", {"parent": cash_mode, "company": name}, "default_account"
	)
	default = facts["cost_center"]
	usable = not default or _takes_entries(default, name, day)
	return DrawerCompany(
		name, facts["default_currency"], cash or None, (default or None) if usable else None, usable
	)


def _takes_entries(cost_center: str, company: str, day: date | None) -> bool:
	"""A cost centre of the Company that is not a group, and that no Cost Center Allocation splits: ERPNext rounds each
	part of a split row, so Cash could change by a cent more or less than the fact. ERPNext splits from the
	allocation's ``valid_from`` on, so posting asks for the entry's ``day``. The form gives none and also refuses a
	split that is still to come."""
	if not frappe.db.exists("Cost Center", {"name": cost_center, "company": company, "is_group": 0}):
		return False
	splits = {"main_cost_center": cost_center, "docstatus": 1}
	if day is not None:
		splits["valid_from"] = ["<=", day]
	return not frappe.db.exists("Cost Center Allocation", splits)


def account_facts(row: DrawerAccount, company: str, day: date | None = None) -> DrawerAccountFacts | None:
	"""None for an account that ``company`` does not have. ``day`` is as in ``_takes_entries``."""
	found = frappe.db.get_value(
		"Account",
		{"name": row.account, "company": company},
		["report_type", "account_type", "account_currency", "is_group", "disabled"],
		as_dict=True,
	)
	if not found:
		return None
	return DrawerAccountFacts(
		report_type=found["report_type"] or "",
		account_type=found["account_type"] or "",
		currency=found["account_currency"] or "",
		is_group=bool(int(found["is_group"] or 0)),
		disabled=bool(int(found["disabled"] or 0)),
		cost_center_ok=not row.cost_center or _takes_entries(row.cost_center, company, day),
	)


def map_problem(rows: Iterable, cash_mode: str | None) -> str | None:
	"""Why these rows can't be saved, or None."""
	try:
		accounts = parse_drawer_cash_map(rows)
	except DrawerCashMapError as exc:
		return str(exc)
	company = read_company(cash_mode)
	if company is None:
		return "set the site's default Company before the drawer cash accounts"
	problems = (
		account_problem(a, account_facts(a, company.name), company) or _disabled_cost_center(a)
		for a in accounts.values()
	)
	return next((p for p in problems if p), None)


def _disabled_cost_center(row: DrawerAccount) -> str | None:
	"""Checked by the form only: ERPNext itself still posts to a disabled cost centre, so a saved row keeps posting."""
	if row.cost_center and frappe.db.get_value("Cost Center", row.cost_center, "disabled"):
		return f"the cost centre {row.cost_center!r} for {row.key!r} is disabled"
	return None
