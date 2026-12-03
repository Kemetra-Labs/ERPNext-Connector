# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1660 (W10 I-3) — the read-only finance report identity, as versioned code.

One custom role and one service user per tenant site, used only by the Connector's report runner
(W10 I-4) through ``frappe.desk.query_report.run`` (blueprint RT-1448 D4, page 80805889 section 5).
The design is the one RT-1449 Step 0 proved on the pinned v16 bench (Confluence 81166337, runs 1-2):

* a custom role (``RT Finance Reader``), never the stock Auditor;
* Custom DocPerm ``read`` + ``report`` on the report doctypes, plus ``read`` on Account (the Bank
  Reconciliation Statement needs it). Custom DocPerm REPLACES a doctype's standard list, so the
  standard rows are copied first (``frappe.permissions.setup_custom_perms``);
* the role added to the Custom Role of each of the nine wave reports, keeping the report's stock
  roles (a Custom Role replaces them too);
* a service user that holds only that role and a Company User Permission on the site's single
  Company (Step 0 V5: without it the role saw another Company's data). It is created with no
  password, no API key and no welcome email, so nobody can log in as it; the Connector uses it
  in-process with ``frappe.set_user``. The role keeps ``desk_access`` (the shape Step 0 proved:
  a user whose roles have no desk access becomes a Website User).

This module imports no frappe. :func:`plan` turns what the site holds (:class:`Observed`) into the
missing changes; :mod:`.site_ops` reads the site and applies them. A new version is a new
``VERSION``; it never touches the chart of accounts or the company template.
"""

from __future__ import annotations

from dataclasses import dataclass, field

VERSION = 1
ROLE = "RT Finance Reader"
# ``.invalid`` is reserved (RFC 2606): no mail can ever be delivered to this address.
SERVICE_USER = "rt-finance-reader@retail-tower.invalid"
SERVICE_USER_FIRST_NAME = "RT Finance Reader"

READ_REPORT_DOCTYPES = (
	"GL Entry",
	"Sales Invoice",
	"Purchase Invoice",
	"Journal Entry",
	"Stock Ledger Entry",
)
READ_ONLY_DOCTYPES = ("Account",)
REPORTS = (
	"Trial Balance",
	"Profit and Loss Statement",
	"Balance Sheet",
	"Cash Flow",
	"General Ledger",
	"Accounts Receivable",
	"Accounts Payable",
	"Stock Balance",
	"Bank Reconciliation Statement",
)

# Every right a DocPerm row can grant. The role's row grants exactly the wanted ones, nothing else.
RIGHTS = (
	"select",
	"read",
	"write",
	"create",
	"delete",
	"submit",
	"cancel",
	"amend",
	"report",
	"export",
	"import",
	"share",
	"print",
	"email",
)


def wanted_rights(doctype: str) -> dict[str, int]:
	granted = {"read", "report"} if doctype in READ_REPORT_DOCTYPES else {"read"}
	return {right: int(right in granted) for right in RIGHTS}


@dataclass(frozen=True)
class Observed:
	"""What the site holds, read by :func:`.site_ops.observe_finance_reader`."""

	company: str
	role_exists: bool = False
	role_desk_access: bool = False
	# doctype -> True once the doctype has its own Custom DocPerm list (standard rows copied)
	custom_perms: dict[str, bool] = field(default_factory=dict)
	# doctype -> the role's permlevel-0 Custom DocPerm rights, or None when the row is absent
	role_rights: dict[str, dict[str, int] | None] = field(default_factory=dict)
	# report -> the roles of its Custom Role, or None when the report has no Custom Role
	report_roles: dict[str, frozenset[str] | None] = field(default_factory=dict)
	user_exists: bool = False
	user_enabled: bool = False
	user_roles: frozenset[str] = frozenset()  # explicit roles; automatic roles left out
	# Company User Permissions of the service user: company -> applies to all doctypes
	company_permissions: dict[str, bool] = field(default_factory=dict)


@dataclass(frozen=True)
class Action:
	kind: str
	target: str

	def __str__(self) -> str:
		return f"{self.kind}:{self.target}"


def plan(o: Observed) -> list[Action]:
	"""The changes that bring the site to this version, in apply order. Empty when nothing is missing."""
	return [*_role_actions(o), *_user_actions(o)]


def _role_actions(o: Observed) -> list[Action]:
	out: list[Action] = []
	if not o.role_exists or not o.role_desk_access:
		out.append(Action("ensure_role", ROLE))
	for doctype in (*READ_REPORT_DOCTYPES, *READ_ONLY_DOCTYPES):
		if not o.custom_perms.get(doctype):
			out.append(Action("copy_standard_perms", doctype))
		if o.role_rights.get(doctype) != wanted_rights(doctype):
			out.append(Action("set_role_perm", doctype))
	for report in REPORTS:
		roles = o.report_roles.get(report)
		if roles is None or ROLE not in roles:
			out.append(Action("add_report_role", report))
	return out


def _user_actions(o: Observed) -> list[Action]:
	out: list[Action] = []
	if not o.user_exists:
		out.append(Action("create_user", SERVICE_USER))
	elif not o.user_enabled or o.user_roles != frozenset({ROLE}):
		out.append(Action("set_user_roles", SERVICE_USER))
	for other in sorted(set(o.company_permissions) - {o.company}):
		out.append(Action("remove_company_permission", other))
	if o.company_permissions.get(o.company) is not True:
		out.append(Action("set_company_permission", o.company))
	return out
