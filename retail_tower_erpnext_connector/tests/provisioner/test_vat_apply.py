# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1694 (W10 I-9b) — the ``tenant.vat.apply`` handler (feed 1.3.0-draft "VAT switch").

On the site named by ``erpnextSiteRef``: claimed with a lease, ``erp_configured`` (site check, then the
fenced ``ensure_vat``), ``verified`` and no ``succeeded`` outcome (Backend-Core records it on
``verified``). A site of another tenant or registration is a ``conflict`` and is not written; an older
revision changes nothing; a lost lease stops the work.
"""

import pytest

from retail_tower_erpnext_connector.provisioner import vat
from retail_tower_erpnext_connector.provisioner.config import ProvisionerConfig
from retail_tower_erpnext_connector.provisioner.engine import ProvisioningEngine
from retail_tower_erpnext_connector.provisioner.errors import LeaseLost
from retail_tower_erpnext_connector.provisioner.feed_client import FeedClient
from retail_tower_erpnext_connector.provisioner.outcomes import VERIFIED

from .fakes import ADOPTED_SITE, OTHER_TENANT, REQUEST_ID, FakeClock, FakeFeed, FakeGateway

REV_1 = "01900000-0000-7000-8000-000000000001"
REV_2 = "01900000-0000-7000-8000-000000000002"
REV_3 = "01900000-0000-7000-8000-000000000003"


class Env:
	def __init__(self, **wire):
		self.clock = FakeClock()
		self.feed = FakeFeed(self.clock)
		self.gw = FakeGateway()
		self.config = ProvisionerConfig(
			base_url="https://bc.example", bench_path="/bench", credential_file="/secrets/prov"
		)
		self.feed.add_vat_apply(**wire)
		self.site = self.gw.seed_adopted()
		self.site["companies"] = ["Lab Co"]

	def run(self) -> str:
		(request,) = FeedClient(self.feed).pull().items
		engine = ProvisioningEngine(
			self.gw, FeedClient(self.feed), self.config, clock=self.clock, sleep=lambda s: None
		)
		return engine.process(request)

	@property
	def state(self):
		return self.feed.requests[REQUEST_ID]

	def writes(self) -> list[dict]:
		return [c[3] for c in self.gw.calls if c[0] == "site_op" and c[2] == "ensure_vat"]


def test_the_switch_is_applied_and_verified_without_a_succeeded_outcome():
	env = Env()
	assert env.run() == VERIFIED
	assert env.state.steps == [("claimed", "done"), ("erp_configured", "done"), ("verified", "done")]
	assert env.state.terminal == "succeeded" and env.state.terminal_body is None
	assert env.writes() == [{"registered": True, "revision_id": REV_2}]
	assert env.site["vat_on"] is True and env.site["vat_recorded"] == vat.Recorded(REV_2, True)
	assert set(env.gw.sites) == {ADOPTED_SITE}  # only the bound site; nothing is created


def test_a_site_already_holding_the_revision_is_not_written_again():
	env = Env()
	env.site.update(vat_structure=True, vat_on=True, vat_recorded=vat.Recorded(REV_2, True))
	assert env.run() == VERIFIED
	assert env.writes() == []


def test_an_older_revision_changes_nothing_and_still_verifies():
	env = Env(vatRegistered=False, vatRevisionId=REV_1)
	env.site.update(vat_structure=True, vat_on=True, vat_recorded=vat.Recorded(REV_3, True))
	assert env.run() == VERIFIED
	assert env.site["vat_on"] is True and env.site["vat_recorded"] == vat.Recorded(REV_3, True)


def test_a_site_of_another_registration_is_a_conflict_and_is_not_written():
	env = Env()
	env.site["registration_id"] = "11111111-1111-4111-8111-111111111111"
	assert env.run() == "conflict"
	assert env.state.terminal == "conflict" and env.writes() == []


def test_a_site_with_another_tenants_marker_is_a_conflict():
	env = Env()
	env.site["marker"] = {"rt_tenant_id": OTHER_TENANT}
	assert env.run() == "conflict"
	assert env.writes() == []


def test_a_missing_site_is_a_conflict():
	env = Env(erpnextSiteRef="gone.localhost")
	assert env.run() == "conflict"


def test_a_request_without_vat_fields_is_rejected():
	env = Env()
	env.state.wire.pop("vatRegistered")
	env.state.wire.pop("vatRevisionId")
	assert env.run() == "rejected"
	assert env.writes() == []


def test_a_lost_lease_stops_the_work():
	env = Env()
	original = env.feed._rotate_ack

	def lose_after_claim(s, body, headers):
		if body.get("step") == "erp_configured":
			s.lease_id = "superseded"
		return original(s, body, headers)

	env.feed._rotate_ack = lose_after_claim
	with pytest.raises(LeaseLost):
		env.run()
	assert ("verified", "done") not in env.state.steps
