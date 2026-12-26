# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""Frappe-backed :class:`~.write_off_flow.WriteOffErpPort` (RTV-32).

A write-off is a Stock Entry like a transfer leg, so the reading, submitting and read-back are the transfer port's. This
adds only the settings and the Company's cost center.
"""

from __future__ import annotations

import frappe

from .. import write_off_settings
from ..write_off_account import account_problem
from .frappe_count_port import _reads
from .frappe_transfer_port import FrappeTransferPort


class FrappeWriteOffPort(FrappeTransferPort):
	@_reads
	def write_off_account(self) -> str | None:
		return write_off_settings.configured_account()

	@_reads
	def account_problem(self, account: str, company: str) -> str | None:
		return account_problem(account, write_off_settings.account_facts(account), company)

	@_reads
	def cost_center(self, company: str) -> str | None:
		return frappe.db.get_value("Company", company, "cost_center")
