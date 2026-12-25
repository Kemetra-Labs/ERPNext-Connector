# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""A read that must not run long: MariaDB itself ends the query with an error (1969) when its time is over."""

from __future__ import annotations

import time

import frappe


def limited_sql(query: str, values: dict, deadline: float) -> list:
	"""``deadline`` is a ``time.monotonic()`` moment, so several queries can share one limit. Once it has passed, no
	further query is sent."""
	left = deadline - time.monotonic()
	if left <= 0:
		raise TimeoutError("the time limit shared by these queries is over")
	seconds = max(left, 0.05)  # 0 would mean no limit
	return frappe.db.sql(f"set statement max_statement_time = {seconds:.3f} for {query}", values)
