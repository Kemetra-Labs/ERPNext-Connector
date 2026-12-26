# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-32 — the write-off account of Connector Settings, read from the site. The rule is in ``write_off_account``."""

from __future__ import annotations

import frappe

from .write_off_account import AccountFacts, account_problem


def configured_account() -> str | None:
	return frappe.db.get_single_value("Connector Settings", "write_off_account") or None


def account_facts(name: str) -> AccountFacts | None:
	row = frappe.db.get_value(
		"Account", name, ["company", "is_group", "disabled", "report_type", "account_type"], as_dict=True
	)
	if row is None:
		return None
	return AccountFacts(
		company=row["company"],
		is_group=bool(int(row["is_group"] or 0)),
		disabled=bool(int(row["disabled"] or 0)),
		report_type=row["report_type"] or "",
		account_type=row["account_type"] or "",
	)


def account_problem_of(name: str) -> str | None:
	"""Why ``name`` cannot take a write-off of the site's default Company, or ``None``."""
	company = frappe.db.get_single_value("Global Defaults", "default_company")
	return account_problem(name, account_facts(name), company)
