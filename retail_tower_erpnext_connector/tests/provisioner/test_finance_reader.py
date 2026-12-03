# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1660 (W10 I-3) — the read-only finance report identity: the frappe-free plan/diff of
``finance_reader.plan`` and its place in the step engine. The site-side apply runs on a real bench in
``tests/test_provisioner_finance_reader_db.py``."""

from dataclasses import replace

import pytest

from retail_tower_erpnext_connector.provisioner import finance_reader as fr

from .fakes import REQUEST_ID, SITE
from .test_engine import Env

COMPANY = "Example Trading Co"
OTHER = "Another Co"


def _complete() -> fr.Observed:
	"""A site that already holds version 1 exactly."""
	doctypes = (*fr.READ_REPORT_DOCTYPES, *fr.READ_ONLY_DOCTYPES)
	return fr.Observed(
		company=COMPANY,
		role_exists=True,
		role_desk_access=True,
		custom_perms=dict.fromkeys(doctypes, True),
		role_rights={d: fr.wanted_rights(d) for d in doctypes},
		report_roles={r: frozenset({"Accounts User", "Accounts Manager", fr.ROLE}) for r in fr.REPORTS},
		user_exists=True,
		user_enabled=True,
		user_roles=frozenset({fr.ROLE}),
		company_permissions={COMPANY: True},
	)


def _kinds(actions):
	return [str(a) for a in actions]


# --- the wanted rights ----------------------------------------------------------------------------


@pytest.mark.parametrize("doctype", fr.READ_REPORT_DOCTYPES)
def test_report_doctypes_get_read_and_report_and_no_write_right(doctype):
	rights = fr.wanted_rights(doctype)
	assert {r for r, v in rights.items() if v} == {"read", "report"}


def test_account_gets_read_only():
	assert {r for r, v in fr.wanted_rights("Account").items() if v} == {"read"}


def test_the_wave_reports_and_doctypes_are_the_step_0_set():
	assert len(fr.REPORTS) == 9 and len(set(fr.REPORTS)) == 9
	assert set(fr.READ_REPORT_DOCTYPES) == {
		"GL Entry",
		"Sales Invoice",
		"Purchase Invoice",
		"Journal Entry",
		"Stock Ledger Entry",
	}
	assert fr.READ_ONLY_DOCTYPES == ("Account",)
	assert fr.ROLE == "RT Finance Reader" and fr.SERVICE_USER.endswith(".invalid")


# --- plan / diff -----------------------------------------------------------------------------------


def test_an_empty_site_gets_the_whole_identity_in_apply_order():
	actions = _kinds(fr.plan(fr.Observed(company=COMPANY)))
	doctypes = (*fr.READ_REPORT_DOCTYPES, *fr.READ_ONLY_DOCTYPES)
	expected = [f"ensure_role:{fr.ROLE}"]
	for d in doctypes:
		expected += [f"copy_standard_perms:{d}", f"set_role_perm:{d}"]
	expected += [f"add_report_role:{r}" for r in fr.REPORTS]
	expected += [f"create_user:{fr.SERVICE_USER}", f"set_company_permission:{COMPANY}"]
	assert actions == expected
	# the role exists before any permission names it, and the user exists before its permission
	assert actions.index(f"create_user:{fr.SERVICE_USER}") < actions.index(
		f"set_company_permission:{COMPANY}"
	)


def test_a_complete_site_needs_nothing_so_a_second_run_is_a_no_op():
	assert fr.plan(_complete()) == []


def test_a_role_without_desk_access_is_fixed():
	assert _kinds(fr.plan(replace(_complete(), role_desk_access=False))) == [f"ensure_role:{fr.ROLE}"]


def test_an_extra_right_on_the_role_row_is_taken_back():
	o = _complete()
	widened = {**o.role_rights, "Journal Entry": {**fr.wanted_rights("Journal Entry"), "submit": 1}}
	assert _kinds(fr.plan(replace(o, role_rights=widened))) == ["set_role_perm:Journal Entry"]


def test_standard_rows_are_copied_before_the_role_row_when_the_doctype_has_no_custom_list():
	o = _complete()
	perms = {**o.custom_perms, "Account": False}
	rights = {**o.role_rights, "Account": None}
	assert _kinds(fr.plan(replace(o, custom_perms=perms, role_rights=rights))) == [
		"copy_standard_perms:Account",
		"set_role_perm:Account",
	]


def test_a_report_without_a_custom_role_or_without_the_role_gets_it():
	o = _complete()
	roles = {**o.report_roles, "Trial Balance": None, "Balance Sheet": frozenset({"Accounts User"})}
	assert _kinds(fr.plan(replace(o, report_roles=roles))) == [
		"add_report_role:Trial Balance",
		"add_report_role:Balance Sheet",
	]


def test_an_operator_trimmed_custom_role_that_has_the_role_is_left_alone():
	o = _complete()
	roles = {**o.report_roles, "General Ledger": frozenset({fr.ROLE})}
	assert fr.plan(replace(o, report_roles=roles)) == []


@pytest.mark.parametrize(
	"change",
	[
		{"user_roles": frozenset({fr.ROLE, "Accounts Manager"})},
		{"user_roles": frozenset()},
		{"user_enabled": False},
	],
)
def test_the_user_holds_exactly_the_role_and_is_enabled(change):
	assert _kinds(fr.plan(replace(_complete(), **change))) == [f"set_user_roles:{fr.SERVICE_USER}"]


def test_the_user_is_limited_to_the_site_company_only():
	o = replace(_complete(), company_permissions={OTHER: True, COMPANY: False})
	assert _kinds(fr.plan(o)) == [
		f"remove_company_permission:{OTHER}",
		f"set_company_permission:{COMPANY}",
	]


# --- the engine ------------------------------------------------------------------------------------


def _ops(env: Env) -> list[str]:
	return [c[2] for c in env.gw.calls if c[0] == "site_op" and c[2] != "inspect"]


def test_a_new_site_gets_the_identity_once_in_the_connector_step():
	env = Env()
	env.feed.add()
	assert env.run() == ["succeeded"]
	ops = _ops(env)
	assert ops.count("ensure_finance_reader") == 1
	assert ops.index("bootstrap_stores") < ops.index("ensure_finance_reader") < ops.index("bind_credential")
	assert env.gw.sites[SITE]["finance_reader"] is True


def test_an_existing_site_without_the_identity_gets_only_that_on_a_rerun():
	env = Env()
	env.feed.add()
	env.run()
	env.gw.sites[SITE]["finance_reader"] = False  # provisioned before RT-1660
	env.feed.requests[REQUEST_ID].terminal = None
	env.feed.requests[REQUEST_ID].lease_expires = None
	env.gw.calls.clear()
	assert env.run() == ["succeeded"]
	assert _ops(env) == ["ensure_finance_reader"]


def test_a_failed_apply_fails_the_connector_step_as_transient_and_binds_no_credential():
	env = Env()
	env.feed.add()
	env.gw.fail_op["ensure_finance_reader"] = RuntimeError("bench refused")
	assert env.run() == ["transient"]
	assert env.state.steps[-1] == ("connector_installed", "failed_transient")
	assert "bind_credential" not in _ops(env)


def test_verification_fails_while_the_identity_is_still_incomplete():
	env = Env()
	env.feed.add()
	# the apply "succeeds" but leaves the identity incomplete
	real = env.gw._apply_op

	def no_effect(s, op, args, secret):
		if op != "ensure_finance_reader":
			real(s, op, args, secret)

	env.gw._apply_op = no_effect
	assert env.run() == ["transient"]
	assert env.state.steps[-1] == ("verified", "failed_transient")


# --- the site-side apply loop (frappe stand-in) ----------------------------------------------------


def test_the_site_op_applies_only_the_planned_actions_then_commits_and_clears_the_cache(monkeypatch):
	import sys
	import types

	from retail_tower_erpnext_connector.provisioner import site_ops

	events = []
	frappe = types.ModuleType("frappe")
	frappe.flags = {}
	frappe.db = types.SimpleNamespace(commit=lambda: events.append("commit"))
	frappe.clear_cache = lambda: events.append("clear_cache")
	monkeypatch.setitem(sys.modules, "frappe", frappe)
	monkeypatch.setattr(site_ops, "_one_company", lambda args: COMPANY)
	observed = iter([replace(_complete(), user_enabled=False), _complete()])
	monkeypatch.setattr(site_ops, "observe_finance_reader", lambda company: next(observed))
	monkeypatch.setitem(
		site_ops._FINANCE_READER_APPLY, "set_user_roles", lambda target: events.append(f"apply:{target}")
	)

	first = site_ops.run({"op": "ensure_finance_reader"})
	assert first == {
		"ok": True,
		"version": fr.VERSION,
		"company": COMPANY,
		"applied": [f"set_user_roles:{fr.SERVICE_USER}"],
	}
	assert events == [f"apply:{fr.SERVICE_USER}", "commit", "clear_cache"]
	assert site_ops.run({"op": "ensure_finance_reader"})["applied"] == []


def test_every_planned_action_kind_has_a_site_side_apply():
	from retail_tower_erpnext_connector.provisioner import site_ops

	kinds = {a.kind for a in fr.plan(fr.Observed(company=COMPANY, company_permissions={OTHER: False}))}
	kinds |= {a.kind for a in fr.plan(replace(_complete(), user_enabled=False))}
	assert kinds <= set(site_ops._FINANCE_READER_APPLY)
	assert set(site_ops._FINANCE_READER_APPLY) == kinds
