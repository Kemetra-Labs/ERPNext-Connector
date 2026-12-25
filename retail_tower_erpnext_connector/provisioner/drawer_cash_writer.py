# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-111 — the drawer cash write identity, as versioned code.

The drawer cash leg (``connector/posting/drawer_cash_flow.py``) writes one Journal Entry per drawer cash fact as this
identity: a custom role that may create and submit a Journal Entry (never cancel, amend or delete) and read the
Company, Accounts and Cost Centers it points at, and a service user that holds only that role and a Company User
Permission. Nobody can log in as it: it has no password, no API key and no welcome email. As for the opening write
identity, the standard permission rows of each doctype are copied first, because Custom DocPerm replaces them.

The plan is :func:`finance_reader.plan` with this :data:`IDENTITY`, so all identities share one apply path in
:mod:`.site_ops`. This module imports no frappe. A new version is a new ``VERSION``.
"""

from __future__ import annotations

from ..connector.drawer_cash_writer import ROLE, SERVICE_USER
from .finance_reader import Action, Identity, Observed
from .finance_reader import plan as _plan

VERSION = 1

SUBMIT_DOCTYPES = ("Journal Entry",)
READ_DOCTYPES = ("Company", "Account", "Cost Center")

IDENTITY = Identity(
	role=ROLE,
	user=SERVICE_USER,
	first_name=ROLE,
	granted={
		**{d: frozenset({"select", "read", "write", "create", "submit"}) for d in SUBMIT_DOCTYPES},
		**{d: frozenset({"select", "read"}) for d in READ_DOCTYPES},
	},
)


def plan(o: Observed) -> list[Action]:
	"""The changes that bring the site to this version, in apply order. Empty when nothing is missing."""
	return _plan(o, IDENTITY)
