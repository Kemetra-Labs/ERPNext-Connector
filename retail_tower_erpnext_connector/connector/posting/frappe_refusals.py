# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""What an ERPNext refusal is about, on a site in any language (RTV-122).

ERPNext answers in the language of the user the job runs as, so its English wording alone does not identify a
refusal on, for example, an Arabic site. A refusal is recognised by ERPNext's exception class where it has one,
else by ERPNext's own message, in English or in the site's translation of it. The posting job keeps the site's
language: switching it to English would also change the text stored on the documents.

The class names and messages are those of ERPNext 16.51.0. ``frappe`` is imported inside each function, as in
``frappe_exceptions``.
"""

from __future__ import annotations

import re

# A class is matched by name, so no ERPNext module has to be imported to classify a failure.
_CODE_BY_CLASS = {
	"BackDatedStockTransaction": "back_dated_permission",
	"ClosedAccountingPeriod": "closed_period",
	"FiscalYearError": "closed_period",
	"PartyFrozen": "closed_period",
	"StockFreezeError": "closed_period",
}
# The refusals ERPNext raises as a plain ValidationError, by the source text of their message.
_CODE_BY_MESSAGE = {
	"Books have been closed till the period ending on {0}": "closed_period",
	"You are not authorized to add or update entries before {0}": "closed_period",
	"A Period Closing Voucher is already submitted and an Opening Entry can no longer be created. {0} to learn more.": "closed_period",
	"Stock transactions dated on or before {0} are frozen because the period is closed and the Stock Closing Entry {1} has been generated. To make changes, cancel the Period Closing Voucher first.": "closed_period",
	"Account {0} is frozen": "closed_period",
	"Not authorized to edit frozen Account {0}": "closed_period",
	"Valuation Rate for the Item {0}, is required to do accounting entries for {1} {2}.": "no_valuation_history",
	"Valuation Rate is mandatory if Opening Stock entered": "no_valuation_history",
	"Valuation Rate required for Item {0} at row {1}": "no_valuation_history",
}
_PLACEHOLDER = re.compile(r"\{\w*\}")
_ACTION_FAILED = "Action Failed"


def refusal_code(exc: BaseException) -> str | None:
	"""The refusal code of an ERPNext exception, or ``None`` when it is not one of the known refusals."""
	import frappe

	for cls in type(exc).__mro__:
		if cls.__name__ in _CODE_BY_CLASS:
			return _CODE_BY_CLASS[cls.__name__]
	text = str(exc)
	for message, code in _CODE_BY_MESSAGE.items():
		if any(_is_filled_in(template, text) for template in {message, frappe._(message)}):
			return code
	return None


def _is_filled_in(template: str, text: str) -> bool:
	"""``text`` contains ``template`` with any value in each of its placeholders."""
	parts = [part.strip() for part in _PLACEHOLDER.split(template)]
	return any(parts) and re.search(".*?".join(map(re.escape, parts)), text, re.DOTALL) is not None


def failure_comment(doctype: str, name: str) -> str | None:
	"""The newest comment ERPNext left when a queued submit of this document failed, or ``None``.

	The job writes it in the language of the user it ran as, who is the comment's owner."""
	import frappe
	from frappe.translate import get_user_lang

	comments = frappe.get_all(
		"Comment",
		filters={"reference_doctype": doctype, "reference_name": name, "comment_type": "Comment"},
		fields=["content", "owner"],
		order_by="creation desc",
	)
	for comment in comments:
		labels = {_ACTION_FAILED, frappe._(_ACTION_FAILED, lang=get_user_lang(comment["owner"]))}
		if any(label in (comment["content"] or "") for label in labels):
			return comment["content"]
	return None
