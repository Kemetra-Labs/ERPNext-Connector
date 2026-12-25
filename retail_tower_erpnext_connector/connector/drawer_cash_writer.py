# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-111 — the identity the drawer cash leg writes as.

Its Journal Entries are created and submitted as the ``RT Drawer Cash Writer`` service user, which the provisioner
creates with the least role set (``provisioner/drawer_cash_writer.py``). It is not the opening writer: that identity
may also create invoices, stock documents and parties, which this leg never does.
"""

from __future__ import annotations

from contextlib import AbstractContextManager

from .write_identity import acting_as, identity_ready

ROLE = "RT Drawer Cash Writer"
# ``.invalid`` is reserved (RFC 2606): no mail can ever be delivered to this address.
SERVICE_USER = "rt-drawer-cash-writer@retail-tower.invalid"


def writer_ready() -> bool:
	"""Until the site holds the identity and its rights, the leg posts nothing: the item stays ``failed_transient``."""
	import frappe

	return identity_ready(SERVICE_USER, ROLE) and all(
		frappe.has_permission("Journal Entry", right, user=SERVICE_USER) for right in ("create", "submit")
	)


def as_drawer_cash_writer() -> AbstractContextManager[None]:
	return acting_as(SERVICE_USER)
