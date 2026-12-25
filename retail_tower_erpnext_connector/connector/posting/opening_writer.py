# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1703 — the identity the opening poster writes as.

The opening documents are created and submitted as the ``RT Opening Writer`` service user, which the provisioner
creates with the least role set (``provisioner/opening_writer.py``). Only the writes switch user; every read the
poster makes goes through ``frappe.db``, which checks no permission. The previous session user is always restored.

How the switch works is shared with the other write identities (``connector/write_identity.py``).
"""

from __future__ import annotations

from contextlib import AbstractContextManager

from ..write_identity import acting_as, identity_ready

ROLE = "RT Opening Writer"
# ``.invalid`` is reserved (RFC 2606): no mail can ever be delivered to this address.
SERVICE_USER = "rt-opening-writer@retail-tower.invalid"


def writer_ready() -> bool:
	"""True when the site holds the write identity: the user exists, is enabled and holds the role.

	Until then the poster posts nothing (the work item stays ``failed_transient``) and the heartbeat does not
	advertise the opening kinds."""
	return identity_ready(SERVICE_USER, ROLE)


def as_opening_writer() -> AbstractContextManager[None]:
	"""Run the block as the write identity, then restore the previous session user."""
	return acting_as(SERVICE_USER)
