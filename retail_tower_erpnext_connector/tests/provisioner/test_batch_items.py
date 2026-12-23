# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-36: the provisioner lets a site hold batch Items. The site-side write runs on a real bench in
``tests/test_provisioner_site_ops_db.py``."""

from .fakes import REQUEST_ID, SITE
from .test_engine import Env


def _ops(env: Env) -> list[str]:
	return [c[2] for c in env.gw.calls if c[0] == "site_op" and c[2] != "inspect"]


def test_a_new_site_accepts_batch_items_before_its_stores_exist():
	env = Env()
	env.feed.add()
	assert env.run() == ["succeeded"]
	ops = _ops(env)
	assert ops.count("enable_batch_items") == 1
	assert ops.index("apply_template") < ops.index("enable_batch_items") < ops.index("bootstrap_stores")


def test_an_existing_site_gets_only_the_switch_on_a_rerun():
	env = Env()
	env.feed.add()
	env.run()
	env.gw.sites[SITE]["batch_items"] = False  # provisioned before RTV-36
	env.feed.requests[REQUEST_ID].terminal = None
	env.feed.requests[REQUEST_ID].lease_expires = None
	env.gw.calls.clear()
	assert env.run() == ["succeeded"]
	assert _ops(env) == ["enable_batch_items"]


def test_verification_fails_while_the_switch_is_off():
	env = Env()
	env.feed.add()
	real = env.gw._apply_op

	def no_effect(s, op, args, secret):
		if op != "enable_batch_items":
			real(s, op, args, secret)

	env.gw._apply_op = no_effect
	assert env.run() == ["transient"]
	assert env.state.steps[-1] == ("verified", "failed_transient")
