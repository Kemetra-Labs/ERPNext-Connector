# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""Shared set-up for the ``*_db`` bench tests. Import it inside a test: it needs a connected site."""

import frappe


def ensure_fiscal_year(year: int) -> None:
	"""Make a calendar fiscal year exist, for a test whose documents carry fixed dates in ``year``.

	A fresh bench site has only the fiscal year of the day it was set up, so without this a fixed date stops
	posting when the calendar year changes. The row goes with the test's rollback; call ``frappe.clear_cache``
	after that rollback, because ERPNext caches the list of fiscal years."""
	start, end = f"{year}-01-01", f"{year}-12-31"
	if frappe.db.exists(
		"Fiscal Year", {"year_start_date": ["<=", start], "year_end_date": [">=", end], "disabled": 0}
	):
		return
	frappe.get_doc(
		{"doctype": "Fiscal Year", "year": str(year), "year_start_date": start, "year_end_date": end}
	).insert(ignore_permissions=True)


def ensure_arabic_translations() -> None:
	"""Compile Frappe's and ERPNext's Arabic catalogues when the bench was built without assets, as in CI.

	Without them ERPNext answers in English whatever the language is, and a test of an Arabic site proves nothing."""
	from frappe.gettext.translate import compile_translations

	if frappe._("Action Failed", lang="ar") == "Action Failed":
		for app in ("frappe", "erpnext"):
			compile_translations(app, "ar")
		frappe.translate.clear_cache()
	assert frappe._("Action Failed", lang="ar") != "Action Failed"
