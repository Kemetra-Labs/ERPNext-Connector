# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""Supplier balance reader (RTV-42): reports what ERPNext says the tenant owes its suppliers.

``contracts.py`` and ``reader.py`` are pure, ``transport.py`` calls Backend-Core, ``frappe_glue.py`` reads
ERPNext and ``poller.py`` is the scheduled entrypoint. Contract: ``supplier-balance-feed.yaml``.
"""
