# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1703 — the opening balance write identity, as versioned code.

The opening poster (``connector/posting/opening_flow.py``) creates and submits a tenant's opening documents
through ERPNext's own opening tools. It writes as this identity, never as Administrator and never as the
read-only finance identity (``finance_reader.py``):

* a custom role (``RT Opening Writer``) with Custom DocPerm rows that grant only what the poster does:
  create and submit the four opening documents (Stock Reconciliation, Sales Invoice, Purchase Invoice,
  Journal Entry; never cancel, amend or delete), create the Customer and Supplier mirrors of an opening
  invoice's party, and read the masters those documents point at. As for the finance identity, the
  standard rows of each doctype are copied first, because Custom DocPerm replaces a doctype's standard list;
* a service user that holds only that role and a Company User Permission on the site's single Company.
  It has no password, no API key and no welcome email, so nobody can log in as it; the poster uses it
  in-process with ``frappe.set_user`` around each write (``connector/posting/opening_writer.py``, which
  also holds the role and user names, so the poster and the provisioner cannot drift).

The plan is :func:`finance_reader.plan` with this :data:`IDENTITY`, so both identities share one apply path in
:mod:`.site_ops`. This module imports no frappe. A new version is a new ``VERSION``.
"""

from __future__ import annotations

from ..connector.posting.opening_writer import ROLE, SERVICE_USER
from .finance_reader import Action, Identity, Observed
from .finance_reader import plan as _plan

VERSION = 1
SERVICE_USER_FIRST_NAME = "RT Opening Writer"

SUBMIT_DOCTYPES = ("Stock Reconciliation", "Sales Invoice", "Purchase Invoice", "Journal Entry")
PARTY_DOCTYPES = ("Customer", "Supplier")
READ_DOCTYPES = ("Company", "Item", "Warehouse", "Account", "Cost Center")

IDENTITY = Identity(
	role=ROLE,
	user=SERVICE_USER,
	first_name=SERVICE_USER_FIRST_NAME,
	granted={
		**{d: frozenset({"select", "read", "write", "create", "submit"}) for d in SUBMIT_DOCTYPES},
		**{d: frozenset({"select", "read", "create"}) for d in PARTY_DOCTYPES},
		**{d: frozenset({"select", "read"}) for d in READ_DOCTYPES},
	},
)


def plan(o: Observed) -> list[Action]:
	"""The changes that bring the site to this version, in apply order. Empty when nothing is missing."""
	return _plan(o, IDENTITY)
