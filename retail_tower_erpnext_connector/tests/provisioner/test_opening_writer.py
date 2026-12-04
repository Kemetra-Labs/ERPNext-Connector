# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1703 — the opening balance write identity: the frappe-free plan of ``opening_writer.plan`` and its place
in the step engine. The site-side apply and the poster writing as it run on a real bench in
``tests/test_opening_db.py``."""

from dataclasses import replace

import pytest

from retail_tower_erpnext_connector.connector.posting import opening_writer as runtime
from retail_tower_erpnext_connector.provisioner import finance_reader as fr
from retail_tower_erpnext_connector.provisioner import opening_writer as ow

from .fakes import REQUEST_ID, SITE
from .test_engine import Env

COMPANY = "Example Trading Co"


def _granted(doctype: str) -> set[str]:
	return {r for r, v in ow.IDENTITY.wanted_rights(doctype).items() if v}


def _complete() -> fr.Observed:
	doctypes = ow.IDENTITY.doctypes()
	return fr.Observed(
		company=COMPANY,
		role_exists=True,
		role_desk_access=True,
		custom_perms=dict.fromkeys(doctypes, True),
		role_rights={d: ow.IDENTITY.wanted_rights(d) for d in doctypes},
		user_exists=True,
		user_enabled=True,
		user_roles=frozenset({ow.ROLE}),
		company_permissions={COMPANY: True},
	)


def _kinds(actions):
	return [str(a) for a in actions]


def test_the_poster_and_the_provisioner_name_the_same_identity():
	assert (ow.ROLE, ow.SERVICE_USER) == (runtime.ROLE, runtime.SERVICE_USER)
	assert ow.SERVICE_USER.endswith(".invalid")  # no mail can ever reach it
	assert ow.ROLE != fr.ROLE and ow.SERVICE_USER != fr.SERVICE_USER  # never the read identity


@pytest.mark.parametrize("doctype", ow.SUBMIT_DOCTYPES)
def test_the_opening_documents_can_be_created_and_submitted_but_never_cancelled_amended_or_deleted(doctype):
	assert _granted(doctype) == {"select", "read", "write", "create", "submit"}


@pytest.mark.parametrize("doctype", ow.PARTY_DOCTYPES)
def test_party_mirrors_can_be_created_but_not_edited_or_deleted(doctype):
	assert _granted(doctype) == {"select", "read", "create"}


@pytest.mark.parametrize("doctype", ow.READ_DOCTYPES)
def test_the_masters_are_read_only(doctype):
	assert _granted(doctype) == {"select", "read"}


def test_the_identity_touches_no_report_and_no_ledger_doctype():
	assert ow.IDENTITY.reports == ()
	assert not {"GL Entry", "Stock Ledger Entry", "Payment Entry", "Bin"} & set(ow.IDENTITY.doctypes())


def test_an_empty_site_gets_the_whole_identity_in_apply_order():
	actions = _kinds(ow.plan(fr.Observed(company=COMPANY)))
	assert actions[0] == f"ensure_role:{ow.ROLE}"
	for doctype in ow.IDENTITY.doctypes():
		assert actions.index(f"copy_standard_perms:{doctype}") < actions.index(f"set_role_perm:{doctype}")
	assert actions[-2:] == [f"create_user:{ow.SERVICE_USER}", f"set_company_permission:{COMPANY}"]
	assert not [a for a in actions if a.startswith("add_report_role")]


def test_a_complete_site_needs_nothing_so_a_second_run_is_a_no_op():
	assert ow.plan(_complete()) == []


def test_a_cancel_right_added_by_hand_is_taken_back():
	o = _complete()
	widened = {**o.role_rights, "Journal Entry": {**ow.IDENTITY.wanted_rights("Journal Entry"), "cancel": 1}}
	assert _kinds(ow.plan(replace(o, role_rights=widened))) == ["set_role_perm:Journal Entry"]


def test_a_second_role_on_the_user_is_taken_back():
	o = replace(_complete(), user_roles=frozenset({ow.ROLE, "System Manager"}))
	assert _kinds(ow.plan(o)) == [f"set_user_roles:{ow.SERVICE_USER}"]


def test_every_planned_action_kind_has_a_site_side_apply():
	from retail_tower_erpnext_connector.provisioner import site_ops

	kinds = {a.kind for a in ow.plan(fr.Observed(company=COMPANY, company_permissions={"Other": False}))}
	kinds |= {a.kind for a in ow.plan(replace(_complete(), user_enabled=False))}
	assert kinds <= set(site_ops._OPENING_WRITER_APPLY)


def test_the_site_op_applies_the_planned_actions_to_the_writer_not_the_reader(monkeypatch):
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
	monkeypatch.setattr(site_ops, "observe_opening_writer", lambda company: next(observed))
	monkeypatch.setattr(
		site_ops, "_set_user_roles", lambda identity, email: events.append(f"apply:{identity.role}:{email}")
	)
	monkeypatch.setattr(site_ops, "_OPENING_WRITER_APPLY", site_ops._identity_apply(ow.IDENTITY))

	first = site_ops.run({"op": "ensure_opening_writer"})
	assert first == {
		"ok": True,
		"version": ow.VERSION,
		"company": COMPANY,
		"applied": [f"set_user_roles:{ow.SERVICE_USER}"],
	}
	assert events == [f"apply:{ow.ROLE}:{ow.SERVICE_USER}", "commit", "clear_cache"]
	assert site_ops.run({"op": "ensure_opening_writer"})["applied"] == []


# --- the engine ------------------------------------------------------------------------------------


def _ops(env: Env) -> list[str]:
	return [c[2] for c in env.gw.calls if c[0] == "site_op" and c[2] != "inspect"]


def test_a_new_site_gets_the_identity_once_in_the_connector_step():
	env = Env()
	env.feed.add()
	assert env.run() == ["succeeded"]
	ops = _ops(env)
	assert ops.count("ensure_opening_writer") == 1
	assert (
		ops.index("ensure_finance_reader") < ops.index("ensure_opening_writer") < ops.index("bind_credential")
	)
	assert env.gw.sites[SITE]["opening_writer"] is True


def test_an_existing_site_without_the_identity_gets_only_that_on_a_rerun():
	env = Env()
	env.feed.add()
	env.run()
	env.gw.sites[SITE]["opening_writer"] = False  # provisioned before RT-1703
	env.feed.requests[REQUEST_ID].terminal = None
	env.feed.requests[REQUEST_ID].lease_expires = None
	env.gw.calls.clear()
	assert env.run() == ["succeeded"]
	assert _ops(env) == ["ensure_opening_writer"]


def test_verification_fails_while_the_identity_is_still_incomplete():
	env = Env()
	env.feed.add()
	real = env.gw._apply_op

	def no_effect(s, op, args, secret):
		if op != "ensure_opening_writer":
			real(s, op, args, secret)

	env.gw._apply_op = no_effect
	assert env.run() == ["transient"]
	assert env.state.steps[-1] == ("verified", "failed_transient")
