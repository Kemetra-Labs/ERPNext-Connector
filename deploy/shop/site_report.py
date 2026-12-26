"""RTV-128: read-only facts about an ERPNext site, for a restore. Runs inside the backend container, from sites/:

  ... /home/frappe/frappe-bench/env/bin/python - <site> summary      < site_report.py    what a restored copy holds, as key=value lines
  ... /home/frappe/frappe-bench/env/bin/python - <site> posting-log  < site_report.py    every document the Connector made that still exists
  ... /home/frappe/frappe-bench/env/bin/python - <site> items        < site_report.py    every Item code on the site

`posting-log` is the input of Backend-Core's `erp-restore-reoffer --erp-log -`: source system, external id and document
name, tab-separated, with a header. `items` is the input of `erp-restore-reoffer items --erp-items -`: the line
`item_code`, then one code a line. No mode prints a price, a customer or a secret.
"""

import sys

import frappe
from frappe.utils.password import decrypt

LOG = "Posting Log"


def summary() -> None:
	print(f"submitted_invoices={frappe.db.count('Sales Invoice', {'docstatus': 1})}")
	newest = frappe.db.sql("SELECT MAX(creation) FROM `tabSales Invoice`")[0][0]
	print(f"newest_invoice={newest or 'none'}")
	if frappe.db.table_exists(LOG):
		print(f"posting_log={frappe.db.count(LOG)}")
	# A wrong encryption key shows only here: every page still opens, but no saved password can be read.
	saved = frappe.db.sql("SELECT password FROM `__Auth` WHERE encrypted = 1 LIMIT 1")
	if saved:
		decrypt(saved[0][0])
	print(f"saved_passwords={'readable' if saved else 'none'}")
	print(f"scheduler={'on' if frappe.db.get_single_value('System Settings', 'enable_scheduler') else 'off'}")


def posting_log() -> None:
	print("source_system\texternal_id\tdocument_name")
	for doctype in frappe.get_all(LOG, distinct=True, pluck="document_doctype", order_by=None):
		if not doctype or not frappe.db.table_exists(doctype):
			continue
		rows = frappe.db.sql(
			f"""SELECT l.source_system, l.external_id, l.document_name FROM `tab{LOG}` l
			JOIN `tab{doctype}` d ON d.name = l.document_name AND d.docstatus = 1
			WHERE l.document_doctype = %s ORDER BY l.creation""",
			(doctype,),
		)
		for row in rows:
			print("\t".join(row))


def items() -> None:
	print("item_code")
	for code in frappe.get_all("Item", pluck="name", order_by="name asc"):
		print(code)


if __name__ == "__main__":
	site, mode = sys.argv[1], sys.argv[2]
	frappe.init(site=site, sites_path=".")
	frappe.connect()
	try:
		frappe.db.sql("SET SESSION TRANSACTION READ ONLY")
		{"summary": summary, "posting-log": posting_log, "items": items}[mode]()
	finally:
		frappe.destroy()
