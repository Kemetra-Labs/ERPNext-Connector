# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""How a posting leg writes as its own service user (RT-1703, RTV-111).

The provisioner creates one service user per write identity, each with the least role set. Only the writes switch
user; every read a leg makes goes through ``frappe.db``, which checks no permission.

frappe is imported inside the functions, so the provisioner and the unit tests can import the callers' names.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager


def identity_ready(user: str, role: str) -> bool:
	"""True when the site holds the identity: the user exists, is enabled and holds the role."""
	import frappe

	if not frappe.db.get_value("User", user, "enabled"):
		return False
	return bool(frappe.db.exists("Has Role", {"parent": user, "parenttype": "User", "role": role}))


@contextmanager
def acting_as(user: str) -> Iterator[None]:
	"""Run the block as ``user``, then restore the previous session user."""
	import frappe

	previous = frappe.session.user
	frappe.set_user(user)
	try:
		yield
	finally:
		frappe.set_user(previous)
