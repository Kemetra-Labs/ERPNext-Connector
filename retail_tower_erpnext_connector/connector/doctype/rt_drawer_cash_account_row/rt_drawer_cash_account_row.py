# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT Drawer Cash Account Row — child table of Connector Settings (RTV-111).

One drawer cash reason → ERPNext Account row, checked on save by ``ConnectorSettings.validate`` and again at posting
(``connector.drawer_cash_map``). No behaviour on the row itself.
"""

from frappe.model.document import Document


class RTDrawerCashAccountRow(Document):
	pass
