# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""Site-side provisioning operations, run INSIDE the site process by the registered bench command
``rt-provision-site-step`` (see ``commands.py``). The orchestrator never imports this module.

Every operation is idempotent (check, then apply) and uses ordinary Frappe mechanisms only:
``setup_complete`` for the base, document inserts (``get_doc().insert()``) so ERPNext's own validations
run, Connector Settings through the document API, and the site config for markers. No direct SQL
into ERPNext tables, no hook, no override. BENCH-VALIDATION: ``tests/test_provisioner_site_ops_db.py``
runs the template on a real site in the nightly bench lane.

Validation note: perpetual inventory and the FIFO setting are written with ``db.set_value`` /
``set_single_value``, which skip Company validation (safe on a brand-new Company, and the operation
is a no-op once they hold the template value); the Mode of Payment, the Customer and the Warehouses
go through document inserts, so ERPNext's own validations run for them.

The credential secret arrives in the spec read from stdin, is assigned to the Connector Settings
password field and is never logged, echoed or written to a file.
"""

from __future__ import annotations

import secrets
from typing import Any

from . import drawer_cash_writer as dcw
from . import finance_reader as fr
from . import opening_writer as ow
from . import vat
from .template import TemplateSpec, spec_for

_SETTINGS = "Connector Settings"
_BATCH_ITEMS = "enable_serial_and_batch_no_for_item"


class OpError(Exception):
	"""A site-side failure with a contract error class; printed as a structured result line."""

	def __init__(self, error_class: str, reason: str) -> None:
		self.error_class = error_class
		self.reason = reason
		super().__init__(reason)


def run(spec: dict) -> dict:
	handlers = {
		"inspect": lambda a, s: inspect(),
		"reset_admin_password": lambda a, s: reset_admin_password(),
		"setup_wizard": lambda a, s: setup_wizard(a),
		"apply_template": lambda a, s: apply_template(a),
		"enable_batch_items": lambda a, s: enable_batch_items(),
		"enable_scheduler": lambda a, s: enable_scheduler(),
		"bootstrap_stores": lambda a, s: bootstrap_stores(a),
		"ensure_finance_reader": lambda a, s: ensure_finance_reader(a),
		"ensure_opening_writer": lambda a, s: ensure_opening_writer(a),
		"ensure_drawer_cash_writer": lambda a, s: ensure_drawer_cash_writer(a),
		"ensure_vat": lambda a, s: ensure_vat(a),
		"bind_credential": lambda a, s: bind_credential(a, s),
		"stage_pending_credential": lambda a, s: stage_pending_credential(a, s),
		"confirm_credential": lambda a, s: confirm_credential(a),
	}
	handler = handlers.get(spec.get("op"))
	if handler is None:
		raise OpError("permanently_rejected", "unknown site operation")
	return handler(spec.get("args") or {}, spec.get("secret"))


# --- reads ---------------------------------------------------------------------------------------


def _template_state(site_config: dict) -> dict | None:
	raw = site_config.get("rt_template_applied")
	if not raw or "@" not in raw:
		return None
	template_id, _, version = raw.rpartition("@")
	return {"id": template_id, "version": int(version)} if version.isdigit() else None


def _store_maps() -> dict:
	import frappe

	settings = frappe.get_single(_SETTINGS)
	warehouses = {r.store_id: r.warehouse for r in settings.warehouse_map or []}
	customers = {r.store_id: r.customer for r in settings.store_customer_map or []}
	return {
		store: {"warehouse": warehouses[store], "customer": customers[store]}
		for store in warehouses
		if store in customers
	}


def inspect() -> dict:
	import frappe
	from frappe.utils import cint
	from frappe.utils.scheduler import is_scheduler_disabled

	apps = frappe.get_installed_apps()
	out: dict[str, Any] = {
		"apps": apps,
		"setup_complete": bool(cint(frappe.db.get_single_value("System Settings", "setup_complete"))),
		"companies": [],
		"default_company": None,
		"template": _template_state(frappe.get_site_config()),
		"scheduler_enabled": not is_scheduler_disabled(verbose=False),
		"credential_id": None,
		"indexes_ok": False,
		"stores": {},
		"versions": _versions(apps),
	}
	if "erpnext" in apps:
		out["companies"] = frappe.get_all("Company", pluck="name")
		out["batch_items_enabled"] = _batch_items_enabled()
		out["default_company"] = frappe.db.get_single_value("Global Defaults", "default_company")
		if len(out["companies"]) == 1:  # RT-1660: what the finance read identity still lacks
			out["finance_reader_pending"] = [
				str(a) for a in fr.plan(observe_finance_reader(out["companies"][0]))
			]
			out["opening_writer_pending"] = [  # RT-1703: what the opening write identity still lacks
				str(a) for a in ow.plan(observe_opening_writer(out["companies"][0]))
			]
			out["drawer_cash_writer_pending"] = [  # RTV-111: the same for the drawer cash write identity
				str(a) for a in dcw.plan(observe_drawer_cash_writer(out["companies"][0]))
			]
			out["vat"] = _vat_state(out["companies"][0])  # RT-1688: structure pending + the switch
	if "retail_tower_erpnext_connector" in apps:
		from ..connector import schema

		out["credential_id"] = frappe.db.get_single_value(_SETTINGS, "dp2_credential_id") or None
		out["registration_id"] = (
			frappe.db.get_single_value(_SETTINGS, "dp2_connector_registration_id") or None
		)
		# RT-1362 S3: whether Connector Settings carry the PENDING slot (``bench migrate`` ran for this
		# Connector version); a rotation checks it before any credential is issued.
		from ..connector import credential_slots

		out["pending_slot"] = credential_slots.has_pending_slot()
		out["indexes_ok"] = schema.index_present(
			"Posting Log", schema.POSTING_LOG_INDEX, schema.POSTING_LOG_COLUMNS
		) and schema.index_present("Sales Invoice", schema.SALES_INVOICE_INDEX, schema.SALES_INVOICE_COLUMNS)
		out["stores"] = _store_maps()
		out["posting_currency"] = frappe.db.get_single_value(_SETTINGS, "posting_currency") or None
		out["tender_methods"] = [r.tender_method for r in frappe.get_single(_SETTINGS).tender_mode_map or []]
	return out


def _versions(apps: list[str]) -> dict:
	import frappe

	out = {"frappe": frappe.__version__}
	if "erpnext" in apps:
		import erpnext

		out["erpnext"] = erpnext.__version__
	if "retail_tower_erpnext_connector" in apps:
		import retail_tower_erpnext_connector as connector

		out["connector"] = getattr(connector, "__version__", None)
	return out


# --- writes --------------------------------------------------------------------------------------


def reset_admin_password() -> dict:
	"""Replace the one-use admin password given to ``new-site`` with a value that is never stored
	(decision OD-9: the Site Administrator password is not stored; an operator resets it on demand)."""
	from frappe.utils.password import update_password

	update_password("Administrator", secrets.token_urlsafe(32), logout_all_sessions=True)
	_commit()
	return {"ok": True}


def _language_name(code: str) -> str:
	import frappe

	name = frappe.db.get_value("Language", code, "language_name")
	if not name:
		raise OpError("permanently_rejected", "language is not available on this site")
	return name


def setup_wizard(args: dict) -> dict:
	import frappe
	from frappe.desk.page.setup_wizard.setup_wizard import setup_complete
	from frappe.utils import cint, now_datetime

	if cint(frappe.db.get_single_value("System Settings", "setup_complete")):
		return {"ok": True, "already": True}
	year = str(now_datetime().year)  # calendar fiscal year (OD-4)
	setup_complete(
		{
			"language": _language_name(args["language"]),
			"country": args["country"],
			"timezone": args["timezone"],
			"currency": args["currency"],
			"company_name": args["company_name"],
			"company_abbr": args["abbr"],
			"chart_of_accounts": args["chart_of_accounts"],
			"fy_start_date": f"{year}-01-01",
			"fy_end_date": f"{year}-12-31",
		}
	)
	_commit()
	return {"ok": True}


def _commit() -> None:
	"""Commit, unless the caller runs the operation inside its own transaction (the bench-lane test
	sets ``frappe.flags.rt_provisioner_no_commit`` and rolls everything back, so it leaves no state)."""
	import frappe

	if not frappe.flags.get("rt_provisioner_no_commit"):
		frappe.db.commit()


def _one_company(args: dict | None = None) -> str:
	"""The site's single Company. ``args["company"]`` names it explicitly (the test runs on a site
	whose own Company it must not touch); it must exist. The engine never passes it."""
	import frappe

	named = (args or {}).get("company")
	if named:
		if not frappe.db.exists("Company", named):
			raise OpError("conflict", "named company does not exist")
		return named
	companies = frappe.get_all("Company", pluck="name")
	if len(companies) != 1:
		raise OpError("conflict", "expected exactly one company on the site")
	return companies[0]


def _ensure_cash_mode(spec: TemplateSpec, company: str) -> None:
	import frappe

	cash = frappe.db.get_value("Company", company, "default_cash_account") or frappe.db.get_value(
		"Account", {"company": company, "account_type": "Cash", "is_group": 0}
	)
	if not frappe.db.exists("Mode of Payment", spec.cash_mode_of_payment):
		frappe.get_doc(
			{"doctype": "Mode of Payment", "mode_of_payment": spec.cash_mode_of_payment, "type": "Cash"}
		).insert()
	mode = frappe.get_doc("Mode of Payment", spec.cash_mode_of_payment)
	if not any(row.company == company for row in mode.accounts):
		mode.append("accounts", {"company": company, "default_account": cash})
		mode.save()


def _ensure_walk_in(spec: TemplateSpec) -> None:
	import frappe

	if frappe.db.exists("Customer", {"customer_name": spec.walk_in_customer}):
		return
	frappe.get_doc(
		{
			"doctype": "Customer",
			"customer_name": spec.walk_in_customer,
			"customer_type": "Individual",
			"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}),
			"territory": frappe.db.get_value("Territory", {"is_group": 0}),
		}
	).insert()


def apply_template(args: dict) -> dict:
	"""Template v1 get-or-create. Re-running it changes nothing that already matches."""
	import frappe

	spec = spec_for(args["template_id"], int(args["template_version"]))
	if spec is None:
		raise OpError("permanently_rejected", "unknown template version")
	company = _one_company(args)
	if spec.perpetual_inventory and not frappe.db.get_value("Company", company, "enable_perpetual_inventory"):
		frappe.db.set_value("Company", company, "enable_perpetual_inventory", 1)
	if frappe.db.get_single_value("Stock Settings", "valuation_method") != spec.valuation_method:
		frappe.db.set_single_value("Stock Settings", "valuation_method", spec.valuation_method)
	_ensure_cash_mode(spec, company)
	_ensure_walk_in(spec)
	_commit()
	if not frappe.flags.get("rt_provisioner_no_commit"):
		record_template(spec)  # the check reads this; written last
	return {"ok": True, "company": company}


def record_template(spec: TemplateSpec) -> None:
	"""Record the applied template in the site config (a file, not part of any transaction)."""
	from frappe.installer import update_site_config

	update_site_config("rt_template_applied", spec.key)


def _batch_items_enabled() -> bool:
	import frappe
	from frappe.utils import cint

	return bool(cint(frappe.db.get_single_value("Stock Settings", _BATCH_ITEMS))) and bool(
		cint(frappe.db.get_default(_BATCH_ITEMS))
	)


def enable_batch_items() -> dict:
	"""RTV-36: let the site hold batch and serial Items. ERPNext v16 ships this Stock Settings switch off
	and then refuses such an Item. The default of the same name shows the batch fields on the Item form;
	ERPNext's own patch (``patches/v16_0/enable_serial_batch_setting.py``) writes the same two values.

	Not part of the company template: a site that already holds its template gets it on its next
	provisioning run. It changes no Item and no stock."""
	import frappe

	frappe.db.set_single_value("Stock Settings", _BATCH_ITEMS, 1)
	frappe.db.set_default(_BATCH_ITEMS, 1)
	_commit()
	return {"ok": True}


def enable_scheduler() -> dict:
	from frappe.utils.scheduler import enable_scheduler as enable

	enable()
	_commit()
	return {"ok": True}


def _walk_in_customer(customer_name: str) -> str:
	import frappe

	name = frappe.db.get_value("Customer", {"customer_name": customer_name}, "name")
	if not name:
		raise OpError("failed_transient", "walk-in customer missing: the template is not applied")
	return name


def _warehouse_candidates(store: dict) -> list[str]:
	"""The store's display name, then suffixed forms that get longer, ending with the full store id."""
	label, store_id = store["displayName"], store["storeId"]
	return [label, f"{label} ({store_id[:8]})", f"{label} ({store_id[:12]})", f"{label} ({store_id})"]


def _warehouse_for(store: dict, company: str, taken: dict[str, str]) -> str:
	"""Get-or-create a stock-holding warehouse for the store.

	A candidate is reused only if it is an enabled leaf warehouse not mapped to another store (a
	crashed earlier run may have created it); a group warehouse (ERPNext's own "All Warehouses"), a
	disabled one, or one owned by another store is skipped and the next, longer candidate is tried."""
	import frappe

	for label in _warehouse_candidates(store):
		rows = frappe.get_all(
			"Warehouse",
			filters={"warehouse_name": label, "company": company},
			fields=["name", "is_group", "disabled"],
			limit=1,
		)
		if not rows:
			return _insert_warehouse(label, company)
		row = rows[0]
		if row["is_group"] or row["disabled"] or taken.get(row["name"]) not in (None, store["storeId"]):
			continue
		return row["name"]
	raise OpError("conflict", "no free warehouse name for the store")


def _insert_warehouse(label: str, company: str) -> str:
	import frappe

	parent = frappe.db.get_value(
		"Warehouse", {"company": company, "is_group": 1, "parent_warehouse": ["is", "not set"]}
	)
	doc = frappe.get_doc(
		{"doctype": "Warehouse", "warehouse_name": label, "company": company, "parent_warehouse": parent}
	)
	doc.insert()
	return doc.name


def bootstrap_stores(args: dict) -> dict:
	"""One warehouse per store, the Connector Settings maps (warehouse, store customer), the cash
	tender, and the posting currency. Idempotent; it also runs with no stores (a tenant unlocked before
	its first store exists)."""
	import frappe

	company = _one_company(args)
	customer = _walk_in_customer(args["walk_in_customer"])
	settings = frappe.get_single(_SETTINGS)
	mapped = {r.store_id: r.warehouse for r in settings.warehouse_map or []}
	taken = {warehouse: store for store, warehouse in mapped.items()}
	customers = {r.store_id for r in settings.store_customer_map or []}
	if not settings.posting_currency:
		# Posting stays paused (a CRITICAL compatibility finding) while this is blank; it is the
		# currency the Company was created in, which the profile compares it with.
		settings.posting_currency = frappe.db.get_value("Company", company, "default_currency")
	cash_mode = args.get("cash_mode_of_payment")
	if cash_mode and not any(r.tender_method == "cash" for r in settings.tender_mode_map or []):
		# OD-4: Cash is the only launch tender. Get-or-create: an operator's row is never replaced.
		settings.append("tender_mode_map", {"tender_method": "cash", "mode_of_payment": cash_mode})
	for store in args["stores"]:
		if store["storeId"] not in mapped:
			warehouse = _warehouse_for(store, company, taken)
			settings.append("warehouse_map", {"store_id": store["storeId"], "warehouse": warehouse})
			taken[warehouse] = store["storeId"]
		if store["storeId"] not in customers:
			settings.append("store_customer_map", {"store_id": store["storeId"], "customer": customer})
	settings.save()
	_commit()
	return {"ok": True}


# --- RT-1660: the read-only finance report identity ------------------------------------------------


def _automatic_roles() -> frozenset[str]:
	from frappe import permissions

	return frozenset(getattr(permissions, "AUTOMATIC_ROLES", ("Administrator", "Guest", "All", "Desk User")))


def _custom_role_name(report: str) -> str | None:
	import frappe

	return frappe.db.get_value("Custom Role", {"report": report}, "name")


def observe_finance_reader(company: str) -> fr.Observed:
	"""Read what the site holds of the finance read identity (no writes)."""
	return _observe_identity(fr.IDENTITY, company)


def observe_opening_writer(company: str) -> fr.Observed:
	"""Read what the site holds of the opening write identity (no writes)."""
	return _observe_identity(ow.IDENTITY, company)


def observe_drawer_cash_writer(company: str) -> fr.Observed:
	"""Read what the site holds of the drawer cash write identity (no writes)."""
	return _observe_identity(dcw.IDENTITY, company)


def _observe_identity(identity: fr.Identity, company: str) -> fr.Observed:
	import frappe

	custom_perms, role_rights = {}, {}
	for doctype in identity.doctypes():
		custom_perms[doctype] = bool(frappe.db.exists("Custom DocPerm", {"parent": doctype}))
		row = frappe.db.get_value(
			"Custom DocPerm",
			{"parent": doctype, "role": identity.role, "permlevel": 0},
			list(fr.RIGHTS),
			as_dict=True,
		)
		role_rights[doctype] = {r: int(row.get(r) or 0) for r in fr.RIGHTS} if row else None
	report_roles = {}
	for report in identity.reports:
		name = _custom_role_name(report)
		report_roles[report] = (
			frozenset(
				frappe.get_all(
					"Has Role", filters={"parent": name, "parenttype": "Custom Role"}, pluck="role"
				)
			)
			if name
			else None
		)
	user = frappe.db.get_value("User", identity.user, ["name", "enabled"], as_dict=True)
	roles = (
		frozenset(
			frappe.get_all("Has Role", filters={"parent": identity.user, "parenttype": "User"}, pluck="role")
		)
		- _automatic_roles()
		if user
		else frozenset()
	)
	permissions = {
		row["for_value"]: bool(row["apply_to_all_doctypes"])
		for row in frappe.get_all(
			"User Permission",
			filters={"user": identity.user, "allow": "Company"},
			fields=["for_value", "apply_to_all_doctypes"],
		)
	}
	return fr.Observed(
		company=company,
		role_exists=bool(frappe.db.exists("Role", identity.role)),
		role_desk_access=bool(frappe.db.get_value("Role", identity.role, "desk_access")),
		custom_perms=custom_perms,
		role_rights=role_rights,
		report_roles=report_roles,
		user_exists=bool(user),
		user_enabled=bool(user and user.get("enabled")),
		user_roles=roles,
		company_permissions=permissions,
	)


def ensure_finance_reader(args: dict) -> dict:
	"""Bring the finance read identity to ``finance_reader.VERSION``: apply only what :func:`fr.plan`
	finds missing, so a second run changes nothing. Touches no chart of accounts and no template."""
	import frappe

	company = _one_company(args)
	actions = fr.plan(observe_finance_reader(company))
	for action in actions:
		_FINANCE_READER_APPLY[action.kind](action.target)
	_commit()
	frappe.clear_cache()  # Meta, report roles and user permissions are cached
	return {"ok": True, "version": fr.VERSION, "company": company, "applied": [str(a) for a in actions]}


def ensure_opening_writer(args: dict) -> dict:
	"""RT-1703: bring the opening write identity to ``opening_writer.VERSION``, as
	:func:`ensure_finance_reader` does for the read identity (only what the plan finds missing)."""
	import frappe

	company = _one_company(args)
	actions = ow.plan(observe_opening_writer(company))
	for action in actions:
		_OPENING_WRITER_APPLY[action.kind](action.target)
	_commit()
	frappe.clear_cache()
	return {"ok": True, "version": ow.VERSION, "company": company, "applied": [str(a) for a in actions]}


def ensure_drawer_cash_writer(args: dict) -> dict:
	"""RTV-111: bring the drawer cash write identity to ``drawer_cash_writer.VERSION``, the same way."""
	import frappe

	company = _one_company(args)
	actions = dcw.plan(observe_drawer_cash_writer(company))
	for action in actions:
		_DRAWER_CASH_WRITER_APPLY[action.kind](action.target)
	_commit()
	frappe.clear_cache()
	return {"ok": True, "version": dcw.VERSION, "company": company, "applied": [str(a) for a in actions]}


def _ensure_role(role: str) -> None:
	import frappe

	if not frappe.db.exists("Role", role):
		frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 1}).insert(
			ignore_permissions=True
		)
		return
	doc = frappe.get_doc("Role", role)
	doc.desk_access = 1
	doc.save(ignore_permissions=True)


def _copy_standard_perms(doctype: str) -> None:
	from frappe.permissions import setup_custom_perms

	setup_custom_perms(doctype)  # copies the standard rows; a no-op when the list already exists


def _set_role_perm(identity: fr.Identity, doctype: str) -> None:
	import frappe

	rights = identity.wanted_rights(doctype)
	name = frappe.db.get_value("Custom DocPerm", {"parent": doctype, "role": identity.role, "permlevel": 0})
	if name:
		doc = frappe.get_doc("Custom DocPerm", name)
		doc.update(rights)
		doc.save(ignore_permissions=True)
		return
	frappe.get_doc(
		{
			"doctype": "Custom DocPerm",
			"parent": doctype,
			"parenttype": "DocType",
			"parentfield": "permissions",
			"role": identity.role,
			"permlevel": 0,
			**rights,
		}
	).insert(ignore_permissions=True)


def _add_report_role(identity: fr.Identity, report: str) -> None:
	"""Add the role to the report's Custom Role. A new Custom Role starts from the report's stock
	roles, because a Custom Role replaces them (``Report.is_permitted``); an existing one keeps the
	roles an operator gave it."""
	import frappe

	name = _custom_role_name(report)
	if name:
		doc = frappe.get_doc("Custom Role", name)
		if not any(r.role == identity.role for r in doc.roles):
			doc.append("roles", {"role": identity.role})
			doc.save(ignore_permissions=True)
		return
	stock = frappe.get_all("Has Role", filters={"parent": report, "parenttype": "Report"}, pluck="role")
	doc = frappe.new_doc("Custom Role")
	doc.report = report
	doc.set("roles", [{"role": r} for r in sorted({*stock, identity.role})])
	doc.insert(ignore_permissions=True)


def _create_user(identity: fr.Identity, email: str) -> None:
	import frappe

	frappe.get_doc(
		{
			"doctype": "User",
			"email": email,
			"first_name": identity.first_name,
			"send_welcome_email": 0,
			"user_type": "System User",
			"roles": [{"role": identity.role}],
		}
	).insert(ignore_permissions=True)


def _set_user_roles(identity: fr.Identity, email: str) -> None:
	"""Exactly the role (automatic roles kept as Frappe stores them), and enabled."""
	import frappe

	doc = frappe.get_doc("User", email)
	automatic = _automatic_roles()
	keep = [r.role for r in doc.roles if r.role in automatic]
	doc.enabled = 1
	doc.set("roles", [{"role": r} for r in [*keep, identity.role]])
	doc.save(ignore_permissions=True)


def _remove_company_permission(identity: fr.Identity, company: str) -> None:
	import frappe

	for name in frappe.get_all(
		"User Permission",
		filters={"user": identity.user, "allow": "Company", "for_value": company},
		pluck="name",
	):
		frappe.delete_doc("User Permission", name, ignore_permissions=True, force=True)


def _set_company_permission(identity: fr.Identity, company: str) -> None:
	import frappe

	name = frappe.db.get_value(
		"User Permission", {"user": identity.user, "allow": "Company", "for_value": company}
	)
	if name:
		doc = frappe.get_doc("User Permission", name)
		doc.apply_to_all_doctypes = 1
		doc.save(ignore_permissions=True)
		return
	frappe.get_doc(
		{
			"doctype": "User Permission",
			"user": identity.user,
			"allow": "Company",
			"for_value": company,
			"apply_to_all_doctypes": 1,
		}
	).insert(ignore_permissions=True)


def _identity_apply(identity: fr.Identity) -> dict:
	"""The site-side apply of every action kind :func:`fr.plan` can return, bound to one identity."""
	return {
		"ensure_role": _ensure_role,
		"copy_standard_perms": _copy_standard_perms,
		**{
			kind: (lambda target, fn=fn: fn(identity, target))
			for kind, fn in {
				"set_role_perm": _set_role_perm,
				"add_report_role": _add_report_role,
				"create_user": _create_user,
				"set_user_roles": _set_user_roles,
				"remove_company_permission": _remove_company_permission,
				"set_company_permission": _set_company_permission,
			}.items()
		},
	}


_FINANCE_READER_APPLY = _identity_apply(fr.IDENTITY)
_OPENING_WRITER_APPLY = _identity_apply(ow.IDENTITY)
_DRAWER_CASH_WRITER_APPLY = _identity_apply(dcw.IDENTITY)


def _site_naive(iso: str):
	from frappe.utils import convert_utc_to_system_timezone, get_datetime

	return convert_utc_to_system_timezone(get_datetime(iso.replace("Z", "+00:00"))).replace(tzinfo=None)


def bind_credential(args: dict, secret: str | None) -> dict:
	"""Write the issued credential into Connector Settings, in-process. The secret is assigned to the
	Password field (encrypted on save) and goes nowhere else."""
	import frappe

	if not secret:
		raise OpError("permanently_rejected", "no credential supplied")
	settings = frappe.get_single(_SETTINGS)
	settings.dp2_base_url = args["base_url"]
	settings.dp2_token = secret
	settings.dp2_connector_registration_id = args["registration_id"]
	settings.dp2_credential_id = args["credential_id"]
	settings.dp2_credential_issued_at = _site_naive(args["issued_at"])
	settings.dp2_credential_expires_at = _site_naive(args["expires_at"])
	# RT-1362 S3: the exact UTC issue time, the fence a later rotation's pending-slot write compares with
	# (the site-local Datetime above is ambiguous in a DST fall-back hour).
	settings.dp2_current_credential_issued_at_utc = args["issued_at"]
	settings.save()
	_commit()
	return {"ok": True}


def stage_pending_credential(args: dict, secret: str | None) -> dict:
	"""RT-1362 S3 (``credential.rotate``, step 4): write the rotated credential into the PENDING slot of
	Connector Settings, never the CURRENT one, as a compare-and-set on ``issuedAt``.

	Returns ``{"ok": True, "staged": "write" | "noop" | "stale" | "expired" | "deferred"}``; all but
	``write`` and ``noop`` write nothing (a newer worker owns the rotation, the writer's lease
	``args["deadline"]`` passed, or the slot's occupant could not be settled). A site whose Connector
	Settings have no pending slot yet (``bench migrate`` has not run for this Connector version) is a
	``compatibility`` failure: nothing is written. The slot is read and written through
	:mod:`..connector.credential_slots` (a locking read of the settings, Frappe's password API), so a
	poller promoting at the same moment is serialised with this write.

	Before a write REPLACES an occupied PENDING slot, the occupant is settled by one heartbeat
	authenticated with it alone: Backend-Core may already have accepted it (a lost 2xx, the rotation
	succeeded), in which case it is promoted to CURRENT first; a 401/403 shows it revoked; any other
	answer, or none, defers the write (stop and re-pull), so the only working credential is never lost."""
	from ..connector import credential_slots

	if not secret:
		raise OpError("permanently_rejected", "no credential supplied")
	if not credential_slots.has_pending_slot():
		raise OpError("compatibility", "Connector Settings have no pending credential slot")
	try:
		if not _settle_occupant(args["credential_id"], args["issued_at"]):
			_commit()  # a promotion of the occupant may have run; nothing of this write
			return {"ok": True, "staged": credential_slots.DEFERRED}
		staged = credential_slots.stage_pending(
			registration_id=args["registration_id"],
			credential_id=args["credential_id"],
			issued_at=args["issued_at"],
			expires_at=args["expires_at"],
			secret=secret,
			deadline=args.get("deadline"),
		)
	except LookupError as exc:
		raise OpError("conflict", "Connector Settings name another registration") from exc
	except ValueError as exc:
		raise OpError("permanently_rejected", "issuedAt or deadline is not a time with a zone") from exc
	_commit()
	return {"ok": True, "staged": staged}


def _settle_occupant(credential_id: str, issued_at: str) -> bool:
	"""True when the PENDING slot may be written: it is empty, holds nothing the write would replace, or
	its occupant was shown revoked (401/403) or was accepted and is now promoted to CURRENT."""
	from ..connector import credential_slots
	from ..connector.health.sender import probe_credential

	occupant = credential_slots.occupant_to_settle(credential_id, issued_at)
	if occupant is None:
		return True
	status = probe_credential(occupant.secret)
	if status in (401, 403):
		return True
	if status is not None and 200 <= status < 300:
		credential_slots.promote_pending(occupant)  # commits; a lost race leaves the slot to the lock
		return True
	return False


def confirm_credential(args: dict) -> dict:
	"""RT-1362 S3 (step 6): make the Connector's next authenticated call now, then report both slots.

	The call is one heartbeat through the shared transport, which presents the PENDING credential and
	promotes it to CURRENT once Backend-Core accepts it; the heartbeat never raises. The caller compares
	the returned ids with the credential it staged. ``args`` is unused (kept for the spec shape)."""
	from ..connector import credential_slots
	from ..connector.health.sender import run_heartbeat

	del args
	run_heartbeat()
	ids = credential_slots.slot_ids()
	_commit()  # the heartbeat's own writes (a promotion commits itself or rolls back as one unit)
	return {"ok": True, **ids}


# --- bench-level (no site) ------------------------------------------------------------------------


def queue_depth() -> dict:
	"""The deepest background-job queue of this bench (Frappe refuses new jobs at its own ceiling)."""
	import frappe
	from frappe.utils.background_jobs import get_queues

	with frappe.init_site():
		return {"depth": max((int(q.count) for q in get_queues()), default=0)}


# --- RT-1688 (W10 I-9a): VAT 14% ------------------------------------------------------------------

_SALES_TEMPLATE = "Sales Taxes and Charges Template"
_ITEM_TEMPLATE = "Item Tax Template"
_PURCHASE_TEMPLATE = "Purchase Taxes and Charges Template"


def _observe_tax_account(company: str, account_name: str):
	import frappe

	return frappe.db.get_value(
		"Account",
		{"company": company, "account_name": account_name},
		["name", "parent_account", "account_type", "tax_rate", "is_group", "disabled"],
		as_dict=True,
	)


def _is_vat_tax_account(account) -> bool:
	return bool(
		account
		and account.account_type == "Tax"
		and vat.normalise_rate(account.tax_rate) == vat.RATE
		and not account.is_group
		and not account.disabled
	)


def _observe_purchase_rows(template: str) -> tuple:
	"""The purchase template's rows. A row that is not ``Add`` to ``Total`` is reported with an impossible
	charge type, so :func:`vat.plan` sees drift and resets the rows."""
	import frappe

	return tuple(
		vat.TaxRow(
			r.charge_type if (r.add_deduct_tax, r.category) == ("Add", "Total") else f"drift:{r.charge_type}",
			r.account_head,
			vat.normalise_rate(r.rate),
			bool(r.included_in_print_rate),
		)
		for r in frappe.get_all(
			"Purchase Taxes and Charges",
			filters={"parent": template, "parenttype": _PURCHASE_TEMPLATE},
			fields=[
				"charge_type",
				"account_head",
				"rate",
				"included_in_print_rate",
				"add_deduct_tax",
				"category",
			],
			order_by="idx asc",
		)
	)


def _tax_group(company: str, holding: str | None) -> str | None:
	"""The Company's *Duties and Taxes* group. ERPNext names it in the site's language, so it is found by that
	English name, else as the one group of type Tax under Liabilities (how ERPNext's own tax setup finds it).

	``holding`` is the group the Output VAT account already sits in. When that is a Tax group under Liabilities it
	stays the answer, so a Tax group added later does not make a finished VAT step ambiguous."""
	import frappe

	groups = frappe.get_all(
		"Account",
		filters={"company": company, "is_group": 1, "account_type": "Tax", "root_type": "Liability"},
		pluck="name",
	)
	if holding in groups:
		return holding
	named = frappe.db.get_value(
		"Account", {"company": company, "account_name": vat.PARENT_ACCOUNT_NAME, "is_group": 1}, "name"
	)
	if named:
		return named
	return groups[0] if len(groups) == 1 else None  # several: which one is the accountant's call


def _observe_item_template(company: str, title: str, wanted: tuple) -> tuple[str | None, tuple, bool]:
	"""``(name, rows, used)`` of one Item Tax Template. A disabled one reads as drift, like a wrong row.
	``used`` is only looked up for a template that is wrong: it reads every table that can name one."""
	import frappe

	found = frappe.db.get_value(
		_ITEM_TEMPLATE, {"company": company, "title": title}, ["name", "disabled"], as_dict=True
	)
	if not found:
		return None, (), False
	rows = tuple(
		(r.tax_type, vat.NOT_APPLICABLE if r.not_applicable else vat.normalise_rate(r.tax_rate))
		for r in frappe.get_all(
			"Item Tax Template Detail",
			filters={"parent": found.name, "parenttype": _ITEM_TEMPLATE},
			fields=["tax_type", "tax_rate", "not_applicable"],
			order_by="idx asc",
		)
	)
	if found.disabled:
		rows = (*rows, ("drift:disabled", ""))
	return found.name, rows, rows != wanted and _item_template_used(found.name)


def _item_template_used(name: str) -> bool:
	"""Any document, a draft or a cancelled one too, names the template (every Link field that can)."""
	import frappe
	from frappe.model.rename_doc import get_link_fields

	return any(
		not field["issingle"] and frappe.db.exists(field["parent"], {field["fieldname"]: name})
		for field in get_link_fields(_ITEM_TEMPLATE)
	)


def observe_vat(company: str) -> vat.Observed:
	"""Read what the site holds of the VAT step (no writes)."""
	import frappe

	account = _observe_tax_account(company, vat.ACCOUNT_NAME)
	parent = _tax_group(company, account.parent_account if account else None)
	input_account = _observe_tax_account(company, vat.INPUT_ACCOUNT_NAME)
	purchase = frappe.db.get_value(
		_PURCHASE_TEMPLATE, {"company": company, "title": vat.PURCHASE_TEMPLATE_TITLE}, "name"
	)
	sales = frappe.db.get_value(
		_SALES_TEMPLATE,
		{"company": company, "title": vat.SALES_TEMPLATE_TITLE},
		["name", "disabled"],
		as_dict=True,
	)
	sales_rows = ()
	if sales:
		sales_rows = tuple(
			vat.TaxRow(
				r.charge_type,
				r.account_head,
				vat.normalise_rate(r.rate),
				bool(r.included_in_print_rate),
			)
			for r in frappe.get_all(
				"Sales Taxes and Charges",
				filters={"parent": sales.name, "parenttype": _SALES_TEMPLATE},
				fields=["charge_type", "account_head", "rate", "included_in_print_rate"],
				order_by="idx asc",
			)
		)
	account_name = account.name if account else ""
	exempt, exempt_rows, exempt_used = _observe_item_template(
		company, vat.EXEMPT_TEMPLATE_TITLE, vat.wanted_exempt_rows(account_name)
	)
	zero, zero_rows, zero_used = _observe_item_template(
		company, vat.ZERO_TEMPLATE_TITLE, vat.wanted_zero_rows(account_name)
	)
	return vat.Observed(
		company=company,
		parent_account=parent,
		account=account.name if account else None,
		account_parent=account.parent_account if account else None,
		account_is_tax=_is_vat_tax_account(account),
		sales_template=sales.name if sales else None,
		sales_rows=sales_rows,
		sales_template_disabled=bool(sales.disabled) if sales else True,
		exempt_template=exempt,
		exempt_rows=exempt_rows,
		exempt_used=exempt_used,
		zero_template=zero,
		zero_rows=zero_rows,
		zero_used=zero_used,
		input_account=input_account.name if input_account else None,
		input_account_parent=input_account.parent_account if input_account else None,
		input_account_is_tax=_is_vat_tax_account(input_account),
		purchase_template=purchase,
		purchase_rows=_observe_purchase_rows(purchase) if purchase else (),
	)


def _vat_state(company: str) -> dict:
	o = observe_vat(company)
	line_templates = vat.line_template_faults(o)
	try:
		actions = vat.plan(o)
		pending = [str(a) for a in actions if a.kind not in vat.LINE_TEMPLATE_KINDS]
		line_templates += [str(a) for a in actions if a.kind in vat.LINE_TEMPLATE_KINDS]
	except vat.VatPlanError as exc:
		pending = [f"blocked:{exc}"]
	recorded = _vat_recorded()
	return {
		"version": vat.VERSION,
		"pending": pending,
		"lineTemplates": line_templates,  # RTV-134: missing, or wrong and in use; only VAT that is on needs them
		"registered": o.sales_template is not None and not o.sales_template_disabled,
		# RT-1694: the revision the site holds and the value it chose (None: no fenced write yet).
		"recorded": None
		if recorded is None
		else {"revisionId": recorded.revision_id, "registered": recorded.registered},
	}


def _vat_recorded(*, for_update: bool = False) -> vat.Recorded | None:
	"""Read from ``tabDefaultValue`` itself, never ``frappe.db.get_default``: that reads the cached
	``defaults`` hash, which a concurrent worker can refill with the old record between another
	writer's cache clear and its commit, so the fence would compare against a stale value.

	``for_update`` makes it a locking (current) read: under REPEATABLE READ a plain read returns the
	transaction's snapshot, taken before the template lock, and could miss a record committed since."""
	import frappe

	raw = frappe.db.get_value(
		"DefaultValue",
		{"parent": "__default", "defkey": vat.RECORD_KEY},
		"defvalue",
		cache=False,
		for_update=for_update,
	)
	return vat.parse_recorded(raw)


def ensure_vat(args: dict) -> dict:
	"""Bring the VAT step to ``vat.VERSION`` and set the switch to ``args["registered"]``: apply only
	what :func:`vat.plan` finds missing, so a second run with the same value changes nothing.

	RT-1694: with a ``revision_id`` key (a UUID or ``None``) the switch is FENCED: it and the recorded
	revision are written in this transaction, under a row lock on the sales template, and only when the
	revision comes after the recorded one; an older or equal revision changes nothing and still succeeds.
	Without the key (an operator's manual run, RT-1688) the switch is set as asked and the record is
	left as it is."""

	try:
		registered = vat.registered_arg(args)
		fenced = "revision_id" in args
		revision_id = vat.revision_arg(args) if fenced else None
	except ValueError as exc:
		raise OpError("permanently_rejected", str(exc)) from exc
	company = _one_company(args)
	observed = observe_vat(company)
	faults = vat.line_template_faults(observed)
	if registered and faults:
		raise OpError(
			"conflict", f"Item Tax Template is wrong and already used, a person must decide: {faults}"
		)
	try:
		actions = vat.plan(observed, None if fenced else registered)
	except vat.VatPlanError as exc:
		raise OpError("conflict", str(exc)) from exc
	applied = list(faults)
	for action in actions:
		# Re-read before each action: a create earlier in the list names the account the rows use.
		if registered or action.kind not in vat.LINE_TEMPLATE_KINDS:
			_VAT_APPLY[action.kind](company, observe_vat(company))
			applied.append(str(action))
		else:
			applied.append(_vat_try_line_template(company, action))
	if fenced:
		applied += _vat_fenced_switch(company, registered, revision_id)
	_commit()
	return {
		"ok": True,
		"version": vat.VERSION,
		"company": company,
		"registered": registered,
		"applied": applied,
	}


def _vat_try_line_template(company: str, action: vat.Action) -> str:
	"""RTV-134: with VAT going (or staying) off a template that cannot be written is reported, not fatal."""
	import frappe

	frappe.db.savepoint("rt_vat_line_template")
	try:
		_VAT_APPLY[action.kind](company, observe_vat(company))
	# NameError: a template whose title was edited still holds the name (DuplicateEntryError is not a ValidationError).
	except (frappe.ValidationError, frappe.NameError) as exc:
		frappe.db.rollback(save_point="rt_vat_line_template")
		return f"failed:{action}:{type(exc).__name__}"
	return str(action)


def _vat_fenced_switch(company: str, registered: bool, revision_id: str | None) -> list[str]:
	"""Set the switch and the record for a newer revision; nothing for an older or equal one."""
	import frappe

	o = observe_vat(company)
	# The row lock serialises two writers of this tenant (a late write of a cancelled request and its
	# successor); the record is then read with a locking read, so the second sees the first one's
	# committed record, not its own older snapshot.
	template = frappe.get_doc(_SALES_TEMPLATE, o.sales_template, for_update=True)
	if not vat.comes_after(revision_id, _vat_recorded(for_update=True)):
		return ["fenced:older_revision"]
	out = []
	want_disabled = 0 if registered else 1
	if int(template.disabled or 0) != want_disabled:
		frappe.db.set_value(_SALES_TEMPLATE, template.name, "disabled", want_disabled)
		out.append(f"{'enable' if registered else 'disable'}_sales_template:{vat.SALES_TEMPLATE_TITLE}")
	frappe.db.set_default(vat.RECORD_KEY, vat.format_recorded(vat.Recorded(revision_id, registered)))
	out.append(f"record_revision:{revision_id or 'none'}")
	return out


def _vat_create_account(company: str, o: vat.Observed, name: str = vat.ACCOUNT_NAME) -> None:
	import frappe

	frappe.get_doc(
		{
			"doctype": "Account",
			"account_name": name,
			"parent_account": o.parent_account,
			"company": company,
			"account_type": "Tax",
			"tax_rate": vat.RATE,
			"is_group": 0,
		}
	).insert(ignore_permissions=True)


def _vat_set_account(company: str, o: vat.Observed, account: str | None = None) -> None:
	import frappe

	account = account or o.account
	doc = frappe.get_doc("Account", account)
	if doc.is_group:
		raise OpError("conflict", f"{account} is a group account; it cannot hold VAT postings")
	doc.account_type = "Tax"
	doc.tax_rate = vat.RATE
	doc.disabled = 0
	doc.save(ignore_permissions=True)


def _vat_sales_rows(o: vat.Observed) -> list[dict]:
	return [
		{
			"charge_type": row.charge_type,
			"account_head": row.account_head,
			"rate": row.rate,
			"included_in_print_rate": int(row.included_in_print_rate),
			"description": vat.ROW_DESCRIPTION,
		}
		for row in vat.wanted_sales_rows(o.account)
	]


def _vat_create_sales_template(company: str, o: vat.Observed) -> None:
	import frappe

	frappe.get_doc(
		{
			"doctype": _SALES_TEMPLATE,
			"title": vat.SALES_TEMPLATE_TITLE,
			"company": company,
			"disabled": 1,  # the switch starts off; only an explicit registered: true turns it on
			"taxes": _vat_sales_rows(o),
		}
	).insert(ignore_permissions=True)


def _vat_set_sales_rows(company: str, o: vat.Observed) -> None:
	import frappe

	doc = frappe.get_doc(_SALES_TEMPLATE, o.sales_template)
	doc.set("taxes", _vat_sales_rows(o))
	doc.save(ignore_permissions=True)


def _vat_item_rows(rows: tuple[tuple[str, str], ...]) -> list[dict]:
	return [
		{
			"tax_type": account,
			"tax_rate": "0" if rate == vat.NOT_APPLICABLE else rate,
			"not_applicable": int(rate == vat.NOT_APPLICABLE),
		}
		for account, rate in rows
	]


def _vat_create_item_template(company: str, title: str, rows: tuple[tuple[str, str], ...]) -> None:
	import frappe

	frappe.get_doc(
		{"doctype": _ITEM_TEMPLATE, "title": title, "company": company, "taxes": _vat_item_rows(rows)}
	).insert(ignore_permissions=True)


def _vat_set_item_rows(name: str, rows: tuple[tuple[str, str], ...]) -> None:
	import frappe

	doc = frappe.get_doc(_ITEM_TEMPLATE, name)
	doc.disabled = 0
	doc.set("taxes", _vat_item_rows(rows))
	doc.save(ignore_permissions=True)


def _vat_purchase_rows(o: vat.Observed) -> list[dict]:
	return [
		{
			"category": "Total",
			"add_deduct_tax": "Add",
			"charge_type": row.charge_type,
			"account_head": row.account_head,
			"rate": row.rate,
			"included_in_print_rate": int(row.included_in_print_rate),
			"description": vat.ROW_DESCRIPTION,
		}
		for row in vat.wanted_purchase_rows(o.input_account)
	]


def _vat_create_purchase_template(company: str, o: vat.Observed) -> None:
	import frappe

	frappe.get_doc(
		{
			"doctype": _PURCHASE_TEMPLATE,
			"title": vat.PURCHASE_TEMPLATE_TITLE,
			"company": company,
			"taxes": _vat_purchase_rows(o),
		}
	).insert(ignore_permissions=True)


def _vat_set_purchase_rows(company: str, o: vat.Observed) -> None:
	import frappe

	doc = frappe.get_doc(_PURCHASE_TEMPLATE, o.purchase_template)
	doc.set("taxes", _vat_purchase_rows(o))
	doc.save(ignore_permissions=True)


def _vat_switch(on: bool):
	def apply(company: str, o: vat.Observed) -> None:
		import frappe

		frappe.db.set_value(_SALES_TEMPLATE, o.sales_template, "disabled", 0 if on else 1)

	return apply


_VAT_APPLY = {
	"create_account": _vat_create_account,
	"set_account": _vat_set_account,
	"create_sales_template": _vat_create_sales_template,
	"set_sales_rows": _vat_set_sales_rows,
	"create_exempt_template": lambda c, o: _vat_create_item_template(
		c, vat.EXEMPT_TEMPLATE_TITLE, vat.wanted_exempt_rows(o.account)
	),
	"set_exempt_rows": lambda c, o: _vat_set_item_rows(o.exempt_template, vat.wanted_exempt_rows(o.account)),
	"create_zero_template": lambda c, o: _vat_create_item_template(
		c, vat.ZERO_TEMPLATE_TITLE, vat.wanted_zero_rows(o.account)
	),
	"set_zero_rows": lambda c, o: _vat_set_item_rows(o.zero_template, vat.wanted_zero_rows(o.account)),
	"create_input_account": lambda c, o: _vat_create_account(c, o, vat.INPUT_ACCOUNT_NAME),
	"set_input_account": lambda c, o: _vat_set_account(c, o, o.input_account),
	"create_purchase_template": _vat_create_purchase_template,
	"set_purchase_rows": _vat_set_purchase_rows,
	"enable_sales_template": _vat_switch(True),
	"disable_sales_template": _vat_switch(False),
}
