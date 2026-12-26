app_name = "retail_tower_erpnext_connector"
app_title = "Retail Tower ERPNext Connector"
app_publisher = "Retail Tower OS"
app_description = (
	"Integration layer between Retail Tower OS (via Data-Pulse-2) and ERPNext / Frappe. "
	"Posts Retail Tower sales to ERPNext and reports ERPNext Bin on-hand stock back."
)
app_email = "admin@rahmaqanater.org"
app_license = "Apache-2.0"

# ERPNext is the ERP/accounting/inventory backend this connector integrates with.
# Declaring it here ensures the app cannot be installed on a site without ERPNext.
# This declares the dependency; the supported VERSION range is documented as policy
# (docs/decisions/version-pin-upgrade-policy.md), not enforced as install-blocking logic.
required_apps = ["erpnext"]

# -----------------------------------------------------------------------------
# Foundation scope (spec 001) registered NO hooks. Spec 006 (sales posting),
# against its reviewed contracts, introduces the first runtime registrations:
#   - fixtures: provenance Custom Fields on Sales Invoice (audit linkage +
#     idempotency key; F-009 — frappe silently drops undeclared fields).
#   - scheduler_events: the posting poller (pull -> post -> ack).
# No doc_events / override_doctype_class are registered (the connector posts via
# its own scheduled worker; it does not intercept ERPNext document events).
# See the constitution (Principle VII) and specs/006-sales-posting-adapter/.
# -----------------------------------------------------------------------------

# Export ONLY the connector's own provenance Custom Fields (scoped by name), never the
# whole Custom Field table — so fixtures sync touches nothing else on the site.
fixtures = [
	{
		"dt": "Custom Field",
		"filters": [
			[
				"name",
				"in",
				[
					"Sales Invoice-rt_source_system",
					"Sales Invoice-rt_external_id",
					"Sales Invoice-rt_sale_ref",
					# RT-16 / RT-14 D6 (authorized, decision 10343): the sale-line identity a
					# partial return is matched on.
					"Sales Invoice Item-rt_line_ref",
					# RT-1422: the provenance of an inventory_count Stock Reconciliation (unique key).
					"Stock Reconciliation-rt_source_system",
					"Stock Reconciliation-rt_external_id",
					# RT-1514: the provenance of a transfer_dispatch / transfer_receive Stock Entry (unique key) and
					# the shipment Transfer line a Stock Entry row belongs to (checked by a receipt).
					"Stock Entry-rt_source_system",
					"Stock Entry-rt_external_id",
					"Stock Entry Detail-rt_transfer_line_ref",
					# RT-1692: the provenance of the purchase documents (unique keys), the purchase line a
					# receipt or invoice row belongs to, and the Retail Tower supplier a Supplier mirrors.
					"Purchase Receipt-rt_source_system",
					"Purchase Receipt-rt_external_id",
					"Purchase Invoice-rt_source_system",
					"Purchase Invoice-rt_external_id",
					# RTV-127: the Retail Tower invoice an opening bill is what is left of.
					"Purchase Invoice-rt_invoice_external_id",
					"Payment Entry-rt_source_system",
					"Payment Entry-rt_external_id",
					"Purchase Receipt Item-rt_line_ref",
					"Purchase Invoice Item-rt_line_ref",
					"Supplier-rt_supplier_ref",
					# RT-1703: the provenance of an opening Journal Entry (unique key) and the Retail Tower
					# customer an opening receivable's Customer mirrors.
					"Journal Entry-rt_source_system",
					"Journal Entry-rt_external_id",
					"Customer-rt_customer_ref",
					# RTV-147: the Retail Tower product an Item was created for (unique key).
					"Item-rt_product_ref",
				],
			]
		],
	}
]

# RT-58 — Gate G5 exactly-once indexes must exist on EVERY site. Frappe's install_app marks all
# patches completed WITHOUT running them (RT-54 root cause), so the patch-only indexes were absent
# on fresh installs. These idempotent hooks ensure both indexes on install and on every migrate
# (fail-loud if one cannot be created); the patches remain for the upgrade path.
after_install = "retail_tower_erpnext_connector.connector.schema.after_install"
after_migrate = "retail_tower_erpnext_connector.connector.schema.after_migrate"

# The posting poller — pulls posting work-items from Data-Pulse-2, posts each to ERPNext,
# and acks the outcome (T093). The job entrypoint lives in the posting module. It runs every
# minute (Frappe's finest cron granularity) for the RT-45 target of a sale reaching ERPNext in
# <= ~1 minute; each run drains up to a bounded number of pages, and Frappe never overlaps two runs
# (it refuses to enqueue a job that is still queued or running). RT-1354: each run first makes sure the
# job's Create Log flag is on (connector/scheduling.py, called from the poller), so Frappe stamps
# last_execution at Start; otherwise a poll that ended past the next minute boundary made the next
# tick skip it. It is done in the poller, not in a migrate hook, so this change stays image-only for
# the lab's rollback class (RT-927: any hooks.py change outside scheduler_events classes as restore).
scheduler_events = {
	"cron": {
		"* * * * *": [
			"retail_tower_erpnext_connector.connector.posting.poller.run_posting_poll",
			# RT-564 — the spec 020 liveness heartbeat to Backend-Core (connectorReportHeartbeat).
			# Its own scheduled job (Frappe runs each listed method as a separate job), so a
			# failing heartbeat never touches posting. Every minute against Backend-Core's 5-minute
			# staleness threshold. Read-only on the ERPNext side.
			"retail_tower_erpnext_connector.connector.health.sender.run_heartbeat",
			# RTV-42 — reports what ERPNext says the tenant owes its suppliers, when Backend-Core asks.
			# Every minute because a person may be waiting for it; its own job, so a slow read never holds
			# back posting. Reads only; an idle tick is one GET.
			"retail_tower_erpnext_connector.connector.supplier_balance.poller.run_supplier_balance_poll",
			# RTV-147 — looks for the Item of a product and creates the missing one, only when Backend-Core
			# asks (off for every tenant until it is approved). Its own job; an idle tick is one GET.
			"retail_tower_erpnext_connector.connector.item_setup.poller.run_item_setup_poll",
		],
		"*/5 * * * *": [
			# The 019 bin-view poller — pulls wanted Bin-view reads from Data-Pulse-2,
			# reads the live ERPNext Bin on-hand per warehouse, and reports the snapshot
			# back (feeds the 017 stock reconciliation). On-hand QUANTITY only; no valuation.
			"retail_tower_erpnext_connector.connector.bin_view.poller.run_bin_view_poll",
			# RT-1436 — the stock-import poller (RT-1287/RT-1288): reads the ERPNext ledger facts
			# Backend-Core asks for and reports them (feeds the Count Cut barrier). The design sets
			# no cadence of its own; 5 minutes matches the bin-view poller, and a tick is bounded
			# to 240 s (_TICK_BUDGET_S), so Frappe's no-overlap rule is never hit. The site-config
			# switch rt_connector_stock_import_enabled still gates every tick (inert when off).
			"retail_tower_erpnext_connector.connector.stock_import.poller.run_stock_import_poll",
		],
	}
}
