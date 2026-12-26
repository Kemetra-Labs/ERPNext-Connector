# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-32 — which ERPNext account may take a stock write-off. Frappe-free.

Which account it is, is the accountant's choice (RTV-31). This only refuses what cannot be right: a write-off is a
loss, so it goes to a Profit and Loss account that is not one of the ledgers another document owns.
"""

from __future__ import annotations

from dataclasses import dataclass

_OWNED_ELSEWHERE = frozenset({"Stock", "Tax", "Receivable", "Payable", "Cash", "Bank"})


@dataclass(frozen=True)
class AccountFacts:
	company: str
	is_group: bool
	disabled: bool
	report_type: str
	account_type: str


def account_problem(name: str, facts: AccountFacts | None, company: str) -> str | None:
	"""``None`` when ``name`` can take a write-off of ``company``."""
	if facts is None:
		return f"account {name!r} does not exist"
	if facts.company != company:
		return f"account {name!r} belongs to company {facts.company!r}, not {company!r}"
	if facts.is_group:
		return f"account {name!r} is a group account"
	if facts.disabled:
		return f"account {name!r} is disabled"
	if facts.report_type != "Profit and Loss":
		return f"account {name!r} is not a Profit and Loss account"
	if facts.account_type in _OWNED_ELSEWHERE:
		return f"account {name!r} is a {facts.account_type} account"
	return None
