# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-147 — item setup: the wire shapes, the rules for one line and the feed client (no frappe)."""

from __future__ import annotations

import pathlib
import types
from datetime import UTC, datetime

import pytest

from retail_tower_erpnext_connector.connector.item_setup import contracts as c
from retail_tower_erpnext_connector.connector.item_setup import flow, transport

REF = "11111111-1111-4111-8111-111111111111"
PRODUCT = "22222222-2222-4222-8222-222222222222"
OTHER = "33333333-3333-4333-8333-333333333333"
CODE = f"RT-{PRODUCT}"


def line_wire(product=PRODUCT, *, create=True, **kw) -> dict:
	wire = {
		"productRef": product,
		"name": "Milk 1L",
		"identifiers": [
			{"type": "barcode", "value": "622100000001", "tenantWide": True},
			{"type": "barcode", "value": "STORE-1", "tenantWide": False},
			{"type": "sku", "value": "MILK-1", "tenantWide": True},
		],
		"trackingMode": "none",
		"expiryRequired": False,
		"unit": {"name": "unit", "sameAs": ["piece", "not listed"]},
		**kw,
	}
	if create:
		wire.setdefault("itemCode", f"RT-{product}")
	return {k: v for k, v in wire.items() if v is not None}


def request_wire(kind="create", *lines, **kw) -> dict:
	return {
		"kind": kind,
		"requestRef": REF,
		"requestedAt": "2026-12-25T10:00:00.000Z",
		"expiresAt": "2026-12-25T10:10:00.000Z",
		"lines": list(lines) or [line_wire(create=kind == "create")],
		**kw,
	}


def request(kind="create", *lines, **kw) -> c.ItemSetupRequest:
	return c.parse_request(request_wire(kind, *lines, **kw))


def facts(code=CODE, ref: str | None = PRODUCT) -> c.ItemFacts:
	return c.ItemFacts(code, "Milk 1L", "Nos", False, True, False, False, False, False, False, ref)


SITE = {
	"units": {"unit": "Nos", "piece": "nos", "box": "Box", "ghost": "Gone"},
	"erpnext_units": {"nos": "Nos", "box": "Box"},
	"item_group": "Products",
	"item_group_has_tax": False,
	"batches_enabled": False,
}


def site(**kw) -> flow.SiteRules:
	return flow.SiteRules(**{**SITE, **kw})


class Port:
	"""An ERPNext that holds what ``items`` says."""

	def __init__(self):
		self.items: dict[str, c.ItemFacts] = {}  # by product reference
		self.others: tuple[c.Candidate, ...] = ()
		self.codes: set[str] = set()
		self.created: list[tuple] = []
		self.looks = 0
		self.on_create = None

	def look(self, line):
		self.looks += 1
		own = self.items.get(line.product_ref)
		return flow.Found(own=own, candidates=() if own else self.others)

	def item_exists(self, item_code):
		return item_code in self.codes

	def create(self, line, unit, item_group):
		if self.on_create:
			self.on_create(line)
		self.created.append((line.item_code, unit, item_group))
		self.items[line.product_ref] = facts(line.item_code, line.product_ref)


def run(port, *, kind="create", rules=None, **kw) -> dict:
	(line,) = request(kind, line_wire(create=kind == "create", **kw)).lines
	return flow.run_line(port, line, rules or site(), kind)


# --- one line -------------------------------------------------------------------------------------


def test_a_missing_item_is_created_once_and_then_only_found():
	port = Port()
	assert run(port) == {
		"productRef": PRODUCT,
		"result": "own_item",
		"createdNow": True,
		"item": facts().to_wire(),
	}
	assert run(port)["createdNow"] is False
	assert port.created == [(CODE, "Nos", "Products")]


def test_a_look_creates_nothing_and_says_that_nothing_is_in_the_way():
	port = Port()
	assert run(port, kind="look") == {"productRef": PRODUCT, "result": "none"}
	assert run(port, kind="look", unit=None) == {"productRef": PRODUCT, "result": "none"}
	assert port.created == []


@pytest.mark.parametrize("kind", ["look", "create"])
def test_an_item_that_may_be_the_product_stops_the_creation_and_hides_no_problem(kind):
	port = Port()
	port.others = (c.Candidate(("barcode", "name"), facts("OLD-1", None), "Box"),)
	result = run(port, kind=kind, rules=site(item_group=None))
	assert result == {
		"productRef": PRODUCT,
		"result": "candidates",
		"candidates": [
			{"matchedBy": ["barcode", "name"], "item": facts("OLD-1", None).to_wire(), "barcodeUnit": "Box"}
		],
		"more": False,
	}
	assert port.created == []


def test_ten_candidates_are_listed_and_the_rest_is_said():
	port = Port()
	port.others = tuple(c.Candidate(("name",), facts(f"OLD-{n}", None)) for n in range(11))
	result = run(port)
	assert len(result["candidates"]) == 10 and result["more"] is True
	assert "barcodeUnit" not in result["candidates"][0]


HELD = [
	({"unit": {"name": "Unit", "sameAs": []}}, {}, "unit_not_listed"),  # never a guess, not even the case
	({"unit": {"name": "ghost", "sameAs": []}}, {}, "unit_not_listed"),
	({"unit": {"name": "crate", "sameAs": ["unit"]}}, {}, "unit_not_listed"),
	({"unit": {"name": "unit", "sameAs": ["box"]}}, {}, "unit_ambiguous"),
	({}, {"item_group": None}, "no_item_group"),
	({}, {"item_group_has_tax": True}, "item_group_has_tax"),
	({"trackingMode": "batch", "expiryRequired": True}, {}, "batches_not_enabled"),
	(
		{"identifiers": [{"type": "barcode", "value": "9" * 141, "tenantWide": True}]},
		{},
		"barcode_not_accepted",
	),
	(
		{"identifiers": [{"type": "barcode", "value": v, "tenantWide": True} for v in ("ab1", "AB1")]},
		{},
		"barcode_not_accepted",
	),
]


@pytest.mark.parametrize("kind", ["look", "create"])
@pytest.mark.parametrize("line, rules, reason", HELD)
def test_what_stands_in_the_way_is_held_by_a_look_and_by_a_creation(kind, line, rules, reason):
	port = Port()
	assert run(port, kind=kind, rules=site(**rules), **line) == {
		"productRef": PRODUCT,
		"result": "held",
		"reason": reason,
	}
	assert port.created == []


def test_a_barcode_of_one_store_is_not_copied_so_it_holds_nothing():
	line = {"identifiers": [{"type": "barcode", "value": "9" * 141, "tenantWide": False}]}
	assert run(Port(), **line)["result"] == "own_item"


def test_a_code_that_another_item_has_is_held():
	port = Port()
	port.codes = {CODE}
	assert run(port)["reason"] == "item_code_taken" and port.created == []


def test_an_insert_that_lost_a_race_reports_the_item_of_the_other_worker():
	port = Port()

	def faster(line):
		port.items[line.product_ref] = facts()
		raise flow.ItemRefused(c.REFUSED_BY_ERPNEXT)

	port.on_create = faster
	result = run(port)
	assert (result["result"], result["createdNow"]) == ("own_item", False)


def test_a_refused_insert_is_held_unless_a_possible_match_appeared_meanwhile():
	port = Port()

	def refuse(_line):
		raise flow.ItemRefused(c.BARCODE_NOT_ACCEPTED)

	port.on_create = refuse
	assert run(port)["reason"] == "barcode_not_accepted"

	def refuse_with_match(_line):
		port.others = (c.Candidate(("barcode",), facts("NEW", None)),)
		raise flow.ItemRefused(c.BARCODE_NOT_ACCEPTED)

	port.on_create = refuse_with_match
	assert run(port)["result"] == "candidates"


# --- all lines ------------------------------------------------------------------------------------


def many(count: int) -> c.ItemSetupRequest:
	return request("create", *(line_wire(f"{n:08d}-2222-4222-8222-222222222222") for n in range(count)))


def run_all(port, wanted, time_is_up=lambda: False):
	problems = []
	results = flow.run_lines(
		port, wanted, site(), time_is_up=time_is_up, broken=lambda line, exc: problems.append(exc)
	)
	assert [r["productRef"] for r in results] == [line.product_ref for line in wanted.lines]
	return [r["result"] for r in results], problems


def test_no_line_starts_after_the_time_is_up():
	answers = iter([False, True, True])
	port = Port()
	results, _ = run_all(port, many(3), lambda: next(answers))
	assert results == ["own_item", "not_reached", "not_reached"] and len(port.created) == 1


def test_one_broken_line_does_not_stop_the_others():
	port = Port()

	def busy(line):
		if line.product_ref.startswith("00000001"):
			raise flow.ErpnextBusy("deadlock")

	port.on_create = busy
	results, problems = run_all(port, many(3))
	assert results == ["own_item", "not_reached", "own_item"] and len(problems) == 1


def test_a_deadlock_with_the_other_worker_reports_the_item_it_made():
	port = Port()

	def other_worker_wins(line):
		port.items[line.product_ref] = facts(line.item_code, line.product_ref)
		raise flow.ErpnextBusy("deadlock")

	port.on_create = other_worker_wins
	result = run(port)
	assert (result["result"], result["createdNow"], port.created) == ("own_item", False, [])


def test_an_erpnext_in_trouble_is_left_alone_after_three_broken_lines():
	port = Port()

	def down(_line):
		raise ConnectionError("gone")

	port.look = down
	results, problems = run_all(port, many(6))
	assert results == ["not_reached"] * 6 and len(problems) == 3


# --- the wire -------------------------------------------------------------------------------------


def test_a_request_is_read_and_an_unknown_field_is_ignored():
	wanted = request("create", line_wire(trackingMode="batch", expiryRequired=True, later="x"), later=1)
	(line,) = wanted.lines
	assert (wanted.kind, wanted.request_ref) == ("create", REF)
	assert wanted.expires_at == datetime(2026, 12, 25, 10, 10, tzinfo=UTC)
	assert (line.batches, line.expiry, line.item_code) == (True, True, CODE)
	assert line.values("barcode") == ("622100000001", "STORE-1")
	assert line.values("barcode", tenant_wide_only=True) == ("622100000001",)
	assert request("look", line_wire(create=False, unit=None)).lines[0].unit is None


@pytest.mark.parametrize(
	"wire",
	[
		request_wire("delete"),
		request_wire(lines=[]),
		request_wire(expiresAt="2026-12-25T10:10:00"),
		request_wire("create", line_wire(itemCode="MILK-1")),
		request_wire("create", line_wire(itemCode=CODE + "-1")),
		request_wire("create", line_wire(trackingMode="serial")),
		request_wire("create", line_wire(name="")),
		request_wire("create", line_wire(expiryRequired="yes", trackingMode="batch")),
		request_wire("create", line_wire(identifiers=[{"type": "qr", "value": "x", "tenantWide": True}])),
	],
)
def test_a_request_that_breaks_the_contract_is_never_worked_on(wire):
	with pytest.raises(ValueError):
		c.parse_request(wire)


@pytest.mark.parametrize("wire", [line_wire(unit=None), line_wire(create=False)])
def test_a_creation_needs_a_unit_and_a_code(wire):
	with pytest.raises(KeyError):
		request("create", wire)


def test_a_replacement_code_is_accepted():
	assert request("create", line_wire(itemCode=CODE + "-2")).lines[0].item_code == CODE + "-2"


def test_reports_carry_only_words_of_the_contract():
	with pytest.raises(ValueError):
		c.held(request().lines[0], "because")
	with pytest.raises(ValueError):
		c.failed_report("because", "now")
	assert c.failed_report("not_ready", "now") == {
		"outcome": "failed",
		"failureCode": "not_ready",
		"observedAt": "now",
	}


# --- the client -----------------------------------------------------------------------------------


class _Transport:
	def __init__(self, status=201, body=None, headers=None, items=()):
		self.status, self.body, self.headers, self.items, self.calls = status, body, headers, items, []

	def get(self, path, *, params, headers):
		self.calls.append((path, headers))
		if self.status == 404:
			error = RuntimeError("404")
			error.response = types.SimpleNamespace(status_code=404)
			raise error
		return {"items": list(self.items)}

	def post(self, path, *, json, headers):
		self.calls.append((path, headers, json))
		return types.SimpleNamespace(status=self.status, body=self.body, headers=self.headers)


def client(**kw):
	fake = _Transport(**kw)
	return transport.ItemSetupClient(fake, correlation_id="corr"), fake


def test_the_pull_answers_the_request_or_nothing():
	assert client(items=[request_wire()])[0].pull_request() == request()
	assert client()[0].pull_request() is None
	assert client(status=404)[0].pull_request() is None  # a Backend-Core without the feed


def test_the_report_goes_under_the_key_of_the_contract():
	feed, fake = client()
	assert feed.report(REF, {"a": 1}).outcome == "recorded"
	path, headers, body = fake.calls[0]
	assert path == f"/api/connector/v1/erpnext/item-setup-requests/{REF}/report" and body == {"a": 1}
	assert headers == {"X-Request-Id": "corr", "Idempotency-Key": f"itemsetup-{REF}"}


@pytest.mark.parametrize(
	"status, outcome",
	[
		(200, "recorded"),
		(400, "invalid"),
		(413, "invalid"),
		(404, "settled"),
		(409, "settled"),
		(503, "busy"),
	],
)
def test_every_answer_has_one_meaning(status, outcome):
	assert client(status=status)[0].report(REF, {}).outcome == outcome


def test_a_busy_answer_says_how_long_to_wait():
	result = client(status=425, headers={"retry-after": "7"})[0].report(REF, {})
	assert (result.outcome, result.retry_after_s) == ("busy", 7)


def test_an_unknown_answer_raises():
	with pytest.raises(RuntimeError):
		client(status=500)[0].report(REF, {})


def test_only_this_module_and_the_give_back_item_create_an_item():
	"""The written rule: posting never resolves, searches for or creates an Item."""
	app = pathlib.Path(flow.__file__).resolve().parents[2]
	writers = {
		str(path.relative_to(app)).replace("\\", "/")
		for path in app.rglob("*.py")
		if "tests" not in path.parts and '"doctype": "Item"' in path.read_text(encoding="utf-8")
	}
	assert "connector/item_setup/frappe_glue.py" in writers
	assert not [w for w in writers if w.startswith("connector/posting/")]
