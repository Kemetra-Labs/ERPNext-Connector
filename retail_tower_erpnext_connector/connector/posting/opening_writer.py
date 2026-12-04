# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1703 — the identity the opening poster writes as.

The opening documents are created and submitted as the ``RT Opening Writer`` service user, which the provisioner
creates with the least role set (``provisioner/opening_writer.py``). Only the writes switch user; every read the
poster makes goes through ``frappe.db``, which checks no permission. The previous session user is always restored.

frappe is imported inside the functions, so the provisioner and the unit tests can import the names.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

ROLE = "RT Opening Writer"
# ``.invalid`` is reserved (RFC 2606): no mail can ever be delivered to this address.
SERVICE_USER = "rt-opening-writer@retail-tower.invalid"


def writer_ready() -> bool:
	"""True when the site holds the write identity: the user exists, is enabled and holds the role.

	Until then the poster posts nothing (the work item stays ``failed_transient``) and the heartbeat does not
	advertise the opening kinds."""
	import frappe

	if not frappe.db.get_value("User", SERVICE_USER, "enabled"):
		return False
	return bool(frappe.db.exists("Has Role", {"parent": SERVICE_USER, "parenttype": "User", "role": ROLE}))


@contextmanager
def as_opening_writer() -> Iterator[None]:
	"""Run the block as the write identity, then restore the previous session user."""
	import frappe

	previous = frappe.session.user
	frappe.set_user(SERVICE_USER)
	try:
		yield
	finally:
		frappe.set_user(previous)
