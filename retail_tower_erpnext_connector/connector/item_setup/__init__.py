# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""Item setup (RTV-147): looks for the ERPNext Item of a Retail Tower product and creates the missing one, only when
Backend-Core asks for it. It never changes an existing Item, and posting never calls it.

``contracts.py`` and ``flow.py`` are pure, ``transport.py`` calls Backend-Core, ``frappe_glue.py`` reads and writes
ERPNext and ``poller.py`` is the scheduled entrypoint. Contract: ``item-setup-feed.yaml``; rules:
``docs/decisions/item-creation.md``.
"""
