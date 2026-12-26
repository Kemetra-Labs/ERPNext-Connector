# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1688 (W10 I-9a) — Egyptian VAT 14% on a tenant site, as versioned code.

Owner decision 2026-12-03 (RT-1685): shelf prices are VAT-inclusive at 14%, and a per-tenant
"VAT registered" switch decides whether the VAT inside each sale is posted. ERPNext computes the tax
itself (official-first: its standard tax engine, no Retail Tower tax maths). Plan: Confluence page
105807873, section 3.

The step holds, for the site's single Company:

* an **Output VAT 14%** ledger account (``account_type`` Tax, rate 14) under the Company's
  *Duties and Taxes* group (found by its type when ERPNext named it in another language, RTV-109);
* the **Sales Taxes and Charges Template** ``RT VAT 14% included``: one row, ``On Net Total``, rate 14,
  ``included_in_print_rate`` 1, on that account. The template's ``disabled`` flag IS the switch: an
  enabled template means the tenant is VAT-registered and the posting builders add its row;
* (version 3, RTV-134) two **Item Tax Templates** on the same account, for the sale lines whose product is not
  taxed at 14%: ``RT VAT zero rated`` (rate 0) and ``RT VAT exempt`` (ERPNext's "Not Applicable"). The Connector
  puts them on the line itself: do NOT assign them to an Item or Item Group, because the compatibility check then
  pauses posting while VAT is on (RTV-106). One that a document already names is never rewritten, because a
  return reads its rate again: :func:`line_template_faults` reports it, the switch cannot be turned on over it,
  and turning the switch off never waits for it;
* (version 2, RT-1692) an **Input VAT 14%** ledger account (``account_type`` Tax, rate 14) under the same
  *Duties and Taxes* group, and the **Purchase Taxes and Charges Template** ``RT VAT 14% purchase``: one
  row, ``On Net Total``, rate 14, **not** included in the print rate (a supplier's cost is net of VAT),
  ``Add`` to the ``Total``, on that account. The purchase builders add its row to a supplier invoice
  whose ``vatApplies`` is true; it is not a switch (Backend-Core refuses ``vatApplies`` for a tenant that
  is not VAT-registered, and the Connector checks the sales switch again). Where Input VAT sits in the
  chart and how it is recovered are accountant sign-off items (plan section 7.4).

A new template is created **disabled**: the switch is only turned on by an explicit
``registered: true``. This module imports no frappe. :func:`plan` turns what the site holds
(:class:`Observed`) into the missing changes; :mod:`.site_ops` reads the site and applies them.
"""

from __future__ import annotations

from dataclasses import dataclass

VERSION = 3
RATE = "14"
ACCOUNT_NAME = "Output VAT 14%"
PARENT_ACCOUNT_NAME = "Duties and Taxes"
SALES_TEMPLATE_TITLE = "RT VAT 14% included"
EXEMPT_TEMPLATE_TITLE = "RT VAT exempt"
ZERO_TEMPLATE_TITLE = "RT VAT zero rated"
NOT_APPLICABLE = "N/A"  # ERPNext's own mark for a tax that does not apply to the line
INPUT_ACCOUNT_NAME = "Input VAT 14%"
PURCHASE_TEMPLATE_TITLE = "RT VAT 14% purchase"
ROW_DESCRIPTION = "VAT 14%"


@dataclass(frozen=True)
class TaxRow:
	"""One Sales (or Purchase) Taxes and Charges row, as compared by :func:`plan`."""

	charge_type: str
	account_head: str
	rate: str  # exact-decimal string, normalised ("14", not "14.000000000")
	included_in_print_rate: bool


@dataclass(frozen=True)
class Observed:
	"""What the site holds, read by :func:`.site_ops.observe_vat`."""

	company: str
	parent_account: str | None = None  # the Company's Duties and Taxes group, when it exists
	account: str | None = None  # the Output VAT 14% account name, when it exists
	account_parent: str | None = None  # that account's parent group (None: not read, or no account)
	account_is_tax: bool = False  # account_type Tax, rate 14, not a group, not disabled
	sales_template: str | None = None
	sales_rows: tuple[TaxRow, ...] = ()
	sales_template_disabled: bool = True
	exempt_template: str | None = None
	exempt_rows: tuple[tuple[str, str], ...] = ()  # (tax_type, tax_rate or NOT_APPLICABLE)
	exempt_used: bool = False  # another document names it: it must not be rewritten
	zero_template: str | None = None
	zero_rows: tuple[tuple[str, str], ...] = ()
	zero_used: bool = False
	# Version 2 (RT-1692): the purchase side. A purchase row is always ``Add`` to ``Total`` (read and
	# checked by site_ops, which reports any other as a drifted row).
	input_account: str | None = None
	input_account_parent: str | None = None
	input_account_is_tax: bool = False
	purchase_template: str | None = None
	purchase_rows: tuple[TaxRow, ...] = ()


@dataclass(frozen=True)
class Action:
	kind: str
	target: str

	def __str__(self) -> str:
		return f"{self.kind}:{self.target}"


class VatPlanError(Exception):
	"""The site cannot hold the VAT step as designed (no Duties and Taxes group, or an Output VAT 14%
	account under another group): fail closed. Moving a ledger account is the accountant's call."""


def normalise_rate(value: object) -> str:
	"""``14.0`` / ``"14.000000000"`` -> ``"14"``; anything unparseable stays as given (never equal)."""
	from decimal import Decimal, InvalidOperation

	try:
		return format(Decimal(str(value)).normalize(), "f")
	except InvalidOperation, ValueError:
		return str(value)


def wanted_sales_rows(account: str) -> tuple[TaxRow, ...]:
	return (TaxRow("On Net Total", account, RATE, True),)


def wanted_purchase_rows(input_account: str) -> tuple[TaxRow, ...]:
	return (TaxRow("On Net Total", input_account, RATE, False),)


def wanted_exempt_rows(account: str) -> tuple[tuple[str, str], ...]:
	return ((account, NOT_APPLICABLE),)


def wanted_zero_rows(account: str) -> tuple[tuple[str, str], ...]:
	return ((account, "0"),)


def _check_placement(o: Observed) -> None:
	"""Fail closed when the Company has no Duties and Taxes group or the account sits elsewhere."""
	if o.parent_account is None:
		raise VatPlanError(
			f"company {o.company!r} has no {PARENT_ACCOUNT_NAME!r} account group, "
			"and not exactly one Tax group under Liabilities"
		)
	for account, parent in ((o.account, o.account_parent), (o.input_account, o.input_account_parent)):
		if account is not None and parent not in (None, o.parent_account):
			raise VatPlanError(f"account {account!r} sits under {parent!r}, not {o.parent_account!r}")


def _piece(name: str | None, ok: bool, kind: str, title: str) -> list[Action]:
	"""``create_<kind>`` when the piece is missing, ``set_<kind>`` when it exists but drifted, else nothing."""
	if name is None:
		return [Action(f"create_{kind}", title)]
	return [] if ok else [Action(f"set_{kind}", name)]


# The actions on the two Item Tax Templates: they never stop the switch from being turned off.
LINE_TEMPLATE_KINDS = frozenset(
	{"create_exempt_template", "set_exempt_rows", "create_zero_template", "set_zero_rows"}
)


def _line_templates(o: Observed) -> tuple[tuple[str, str, str | None, bool, bool], ...]:
	"""``(kind, title, name, right, used)`` of each Item Tax Template."""
	account = o.account
	return (
		(
			"exempt",
			EXEMPT_TEMPLATE_TITLE,
			o.exempt_template,
			account is not None and o.exempt_rows == wanted_exempt_rows(account),
			o.exempt_used,
		),
		(
			"zero",
			ZERO_TEMPLATE_TITLE,
			o.zero_template,
			account is not None and o.zero_rows == wanted_zero_rows(account),
			o.zero_used,
		),
	)


def line_template_faults(o: Observed) -> list[str]:
	"""The Item Tax Templates that are wrong and in use, so no code may repair them (RTV-134)."""
	return [
		f"in_use:{name}"
		for _, _, name, right, used in _line_templates(o)
		if name is not None and not right and used
	]


def _plan_line_templates(o: Observed) -> list[Action]:
	out = []
	for kind, title, name, right, used in _line_templates(o):
		if name is None:
			out.append(Action(f"create_{kind}_template", title))
		elif not right and not used:
			out.append(Action(f"set_{kind}_rows", name))
	return out


def plan(o: Observed, registered: bool | None = None) -> list[Action]:
	"""The changes that bring the site to this version, in apply order. Empty when nothing is missing.

	``registered`` is the wanted switch: ``True`` / ``False`` sets it, ``None`` leaves it as it is
	(``inspect`` uses ``None``: the structure is checked, the tenant's choice is not second-guessed).
	"""
	_check_placement(o)
	out = _piece(o.account, o.account_is_tax, "account", ACCOUNT_NAME)
	if o.sales_template is None:
		out.append(Action("create_sales_template", SALES_TEMPLATE_TITLE))
	elif o.account is None or o.sales_rows != wanted_sales_rows(o.account):
		out.append(Action("set_sales_rows", o.sales_template))
	out += _plan_line_templates(o)
	out += _piece(o.input_account, o.input_account_is_tax, "input_account", INPUT_ACCOUNT_NAME)
	purchase_ok = o.input_account is not None and o.purchase_rows == wanted_purchase_rows(o.input_account)
	if o.purchase_template is None:
		out.append(Action("create_purchase_template", PURCHASE_TEMPLATE_TITLE))
	elif not purchase_ok:
		out.append(Action("set_purchase_rows", o.purchase_template))
	if registered is not None:
		# A template created above starts disabled, so only an explicit ``True`` turns it on.
		currently_on = o.sales_template is not None and not o.sales_template_disabled
		if registered != currently_on:
			kind = "enable_sales_template" if registered else "disable_sales_template"
			out.append(Action(kind, SALES_TEMPLATE_TITLE))
	return out


def registered_arg(args: dict) -> bool:
	"""The request's ``registered`` value; a missing or non-boolean value is refused (fail closed)."""
	value = args.get("registered")
	if not isinstance(value, bool):
		raise ValueError("ensure_vat needs registered: true or false")
	return value


# --- RT-1694: the owner's revision and the site fence ---------------------------------------------
#
# provisioning-feed.yaml 1.3.0-draft "Revision order and the site fence": the site records the VAT
# setting revision it holds next to the switch, and a fenced ``ensure_vat`` sets the switch (and the
# record) only for a revision that comes after the recorded one. Revision ids of one tenant strictly
# increase (UUIDv7, compared as lowercase text); ``None`` (the never-set default ``false``) comes first,
# and a site with no record (provisioned before RT-1694, or never fenced) comes before everything.

RECORD_KEY = "rt_vat_revision"  # a Frappe global default (tabDefaultValue): written in the site transaction
_NULL_REVISION = "-"


@dataclass(frozen=True)
class Recorded:
	"""The revision the site holds and the switch value that revision chose."""

	revision_id: str | None
	registered: bool


def parse_recorded(raw: object) -> Recorded | None:
	"""``"<revision id or -> <0|1>"`` -> :class:`Recorded`; a missing or unreadable record is ``None``."""
	parts = str(raw or "").split()
	if len(parts) != 2 or parts[1] not in ("0", "1"):
		return None
	revision = None if parts[0] == _NULL_REVISION else parts[0].lower()
	return Recorded(revision, parts[1] == "1")


def format_recorded(record: Recorded) -> str:
	return f"{record.revision_id or _NULL_REVISION} {1 if record.registered else 0}"


def comes_after(revision_id: str | None, recorded: Recorded | None) -> bool:
	"""Whether a request's revision is newer than what the site holds (the fence)."""
	if recorded is None:
		return True
	if revision_id is None:
		return False  # the never-set default comes first: it is never newer than any record
	return recorded.revision_id is None or revision_id.lower() > recorded.revision_id


def revision_arg(args: dict) -> str | None:
	"""The request's ``revision_id``: ``None`` or a lowercase UUID; anything else is refused."""
	import uuid

	value = args.get("revision_id")
	if value is None:
		return None
	if not isinstance(value, str):
		raise ValueError("ensure_vat revision_id must be a UUID or null")
	try:
		return str(uuid.UUID(value)).lower()
	except ValueError as exc:
		raise ValueError("ensure_vat revision_id must be a UUID or null") from exc


def holds(recorded: Recorded | None, switch_on: bool, revision_id: str | None) -> bool:
	"""``verified``: the site holds this revision (or a later one) and its switch is that record's value."""
	return (
		recorded is not None and not comes_after(revision_id, recorded) and switch_on == recorded.registered
	)


def site_holds(block: dict | None, revision_id: str | None) -> bool:
	"""``inspect``'s VAT block: the whole step is there and the site holds ``revision_id`` (or a later
	one), with the switch that recorded revision chose. Shared by ``tenant.provision`` and
	``tenant.vat.apply``."""
	if not block or block.get("pending") != []:
		return False
	raw = block.get("recorded")
	recorded = None if raw is None else Recorded(raw["revisionId"], bool(raw["registered"]))
	if recorded is not None and recorded.registered and block.get("lineTemplates"):
		return False  # RTV-134: only VAT that is on needs the Item Tax Templates
	return holds(recorded, bool(block.get("registered")), revision_id)
