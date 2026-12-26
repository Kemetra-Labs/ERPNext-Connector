# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

# Connector Settings — Single DocType (spec 001; fields from specs 006/007, RT-379, RT-883).
# No business logic beyond keeping the poller-owned status fields consistent and refusing a drawer cash account that
# could never post (RTV-111).

import frappe
from frappe.model.document import Document

# RT-379: written by the poller (frappe.db.set_single_value), read-only on the form.
_PROFILE_STATUS_FIELDS = (
	"compatibility_status",
	"compatibility_checked_at",
	"compatibility_fingerprint",
	"compatibility_report",
)
# RT-883: the pollers' feed state, written the same way.
_FEED_STATE_FIELDS = (
	"posting_feed_cursor",
	"bin_view_feed_cursor",
	"bin_view_retry_state",
	"posting_waiting_items",
)


class ConnectorSettings(Document):
	def validate(self):
		# A form opened before the poller's last write carries stale status values; saving it must not
		# roll the status or fingerprint back (a stale fingerprint would also fake a drift event), nor
		# move a feed cursor back.
		for field in _PROFILE_STATUS_FIELDS + _FEED_STATE_FIELDS:
			self.set(field, frappe.db.get_single_value("Connector Settings", field))
		self._check_drawer_cash_accounts()
		self._check_write_off_account()

	def _check_write_off_account(self):
		"""RTV-32: checked only when it changed, so an account that went bad since never stops an operator from saving
		something else. Posting checks it again."""
		account = self.get("write_off_account")
		if not account or account == frappe.db.get_single_value("Connector Settings", "write_off_account"):
			return
		from ...write_off_settings import account_problem_of

		problem = account_problem_of(account)
		if problem:
			frappe.throw(problem, title="Write-off Account")

	def _check_drawer_cash_accounts(self):
		"""RTV-111: checked only when a drawer cash row or the Mode of Payment for cash changed, so an account that went
		bad since never stops an operator from saving something else. Posting checks its own row again."""
		rows = [_drawer_cash_row(r) for r in self.get("drawer_cash_accounts") or []]
		if not rows:
			return
		from ...drawer_cash_settings import map_problem, map_rows, saved_cash_mode

		cash_mode = next(
			(r.mode_of_payment for r in self.get("tender_mode_map") or [] if r.tender_method == "cash"), None
		)
		if rows == [_drawer_cash_row(r) for r in map_rows()] and cash_mode == saved_cash_mode():
			return
		problem = map_problem(rows, cash_mode)
		if problem:
			frappe.throw(problem, title="Drawer Cash Accounts")


def _drawer_cash_row(row) -> dict:
	return {field: row.get(field) or None for field in ("reason", "account", "cost_center")}
