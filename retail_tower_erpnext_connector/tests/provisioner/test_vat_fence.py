# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1694 (W10 I-9b) — the owner's VAT switch on ``tenant.provision`` (feed 1.3.0-draft "VAT switch").

* the feed client reads ``vatRegistered`` / ``vatRevisionId`` tolerantly (absent: ``None``) and fails
  closed on a malformed value;
* the revision fence (``vat.comes_after``): no record < the never-set default < UUIDv7 ids in text
  order, and an equal revision is not newer;
* the engine runs ``ensure_vat`` with the request's switch and revision inside ``erp_configured``,
  after the company template, verifies it, and leaves VAT alone for a request without VAT fields;
* a later revision already on the site is never overwritten by an older request.
"""

import pytest

from retail_tower_erpnext_connector.provisioner import vat
from retail_tower_erpnext_connector.provisioner.feed_client import ProvisioningRequest

from .fakes import REQUEST_ID, SITE, make_wire
from .test_engine import Env

REV_1 = "01900000-0000-7000-8000-000000000001"
REV_2 = "01900000-0000-7000-8000-000000000002"


def _ops(env: Env) -> list[str]:
	return [c[2] for c in env.gw.calls if c[0] == "site_op" and c[2] != "inspect"]


# --- the wire -------------------------------------------------------------------------------------


def test_a_request_without_vat_fields_reads_as_none():
	request = ProvisioningRequest.from_wire(make_wire())
	assert (request.vat_registered, request.vat_revision_id) == (None, None)


def test_the_vat_fields_are_read_from_the_wire():
	request = ProvisioningRequest.from_wire(make_wire(vatRegistered=True, vatRevisionId=REV_1.upper()))
	assert (request.vat_registered, request.vat_revision_id) == (True, REV_1)
	never_set = ProvisioningRequest.from_wire(make_wire(vatRegistered=False, vatRevisionId=None))
	assert (never_set.vat_registered, never_set.vat_revision_id) == (False, None)


@pytest.mark.parametrize("over", [{"vatRegistered": "true"}, {"vatRegistered": 1}, {"vatRevisionId": "x"}])
def test_a_malformed_vat_field_is_refused(over):
	with pytest.raises(ValueError):
		ProvisioningRequest.from_wire(make_wire(**{"vatRegistered": True, "vatRevisionId": None, **over}))


@pytest.mark.parametrize("over", [{"vatRegistered": True}, {"vatRevisionId": REV_1}, {"vatRevisionId": None}])
def test_one_vat_field_without_the_other_is_refused(over):
	with pytest.raises(ValueError):
		ProvisioningRequest.from_wire(make_wire(**over))


# --- the fence ------------------------------------------------------------------------------------


def test_the_revision_order():
	none_held = vat.Recorded(None, False)
	rev1_held = vat.Recorded(REV_1, True)
	assert vat.comes_after(None, None) and vat.comes_after(REV_1, None)
	assert not vat.comes_after(None, none_held) and vat.comes_after(REV_1, none_held)
	assert not vat.comes_after(REV_1, rev1_held) and vat.comes_after(REV_2, rev1_held)
	assert not vat.comes_after(None, rev1_held)
	assert not vat.comes_after(REV_1, vat.Recorded(REV_2, False))


def test_the_record_round_trips_and_an_unreadable_one_is_no_record():
	for record in (vat.Recorded(None, False), vat.Recorded(REV_1, True)):
		assert vat.parse_recorded(vat.format_recorded(record)) == record
	for raw in (None, "", "garbage", f"{REV_1} 2", f"{REV_1}"):
		assert vat.parse_recorded(raw) is None


def test_holds_needs_the_revision_and_the_switch_of_the_record():
	held = vat.Recorded(REV_2, True)
	assert vat.holds(held, True, REV_1) and vat.holds(held, True, REV_2)
	assert not vat.holds(held, False, REV_2)  # the switch disagrees with the record
	assert not vat.holds(vat.Recorded(REV_1, True), True, REV_2)  # an older revision on the site
	assert not vat.holds(None, False, None)


@pytest.mark.parametrize("bad", [7, "not-a-uuid"])
def test_a_malformed_revision_argument_is_refused(bad):
	with pytest.raises(ValueError):
		vat.revision_arg({"revision_id": bad})


# --- the engine -----------------------------------------------------------------------------------


def _env(**wire) -> Env:
	env = Env()
	env.feed.add(**wire)
	return env


def test_the_owners_switch_is_applied_after_the_template_and_verified():
	env = _env(vatRegistered=True, vatRevisionId=REV_1)
	assert env.run() == ["succeeded"]
	ops = _ops(env)
	assert ops.index("ensure_vat") == ops.index("apply_template") + 1
	args = next(c[3] for c in env.gw.calls if c[0] == "site_op" and c[2] == "ensure_vat")
	assert args == {"registered": True, "revision_id": REV_1}
	site = env.gw.sites[SITE]
	assert site["vat_on"] is True and site["vat_recorded"] == vat.Recorded(REV_1, True)


def test_the_never_set_default_creates_the_structure_with_the_switch_off():
	env = _env(vatRegistered=False, vatRevisionId=None)
	assert env.run() == ["succeeded"]
	site = env.gw.sites[SITE]
	assert site["vat_structure"] and not site["vat_on"]
	assert site["vat_recorded"] == vat.Recorded(None, False)


def test_a_request_without_vat_fields_leaves_vat_alone():
	env = _env()
	assert env.run() == ["succeeded"]
	assert "ensure_vat" not in _ops(env)


def test_a_finished_site_is_not_written_again():
	env = _env(vatRegistered=True, vatRevisionId=REV_1)
	env.run()
	env.gw.calls.clear()
	env.feed.requests.clear()
	env.feed.add(vatRegistered=True, vatRevisionId=REV_1)
	assert env.run() == ["succeeded"]
	assert "ensure_vat" not in _ops(env)


def test_an_older_request_never_replaces_a_newer_revision_on_the_site():
	env = _env(vatRegistered=False, vatRevisionId=REV_1)
	env.run()
	site = env.gw.sites[SITE]
	site["vat_on"], site["vat_recorded"] = True, vat.Recorded(REV_2, True)  # a later apply landed
	env.gw.calls.clear()
	env.feed.requests.clear()
	env.feed.add(vatRegistered=False, vatRevisionId=REV_1)
	assert env.run() == ["succeeded"]
	assert site["vat_on"] is True and site["vat_recorded"] == vat.Recorded(REV_2, True)


def test_a_site_whose_switch_disagrees_with_its_record_is_not_verified():
	env = _env(vatRegistered=True, vatRevisionId=REV_1)
	env.run()
	env.gw.sites[SITE]["vat_on"] = False  # someone flipped the template by hand
	env.feed.requests.clear()
	env.feed.add(vatRegistered=True, vatRevisionId=REV_1)
	assert env.run() == ["transient"]  # the fence keeps the hand-flipped value; verified reports it
	assert ("verified", "done") not in env.feed.requests[REQUEST_ID].steps
