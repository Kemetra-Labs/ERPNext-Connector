# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-564 — the heartbeat sender tick, against a frappe stand-in (the RT-39 / RT-379 pattern).

Covered here: a beat sends only the contract's self-reported fields over the pollers' auth-backed
transport (Bearer from ``get_password``, never logged); an unconfigured connector skips; every
failure (transport, 401, 400, 5xx, a broken report, a failing DB probe) ends in one structured log
line and never raises; and posting is unaffected — the heartbeat is its own scheduled job, the
posting tick in the same minute still pulls when the heartbeat fails, and neither poller imports
the heartbeat. The real bench run stays a deferred validation step (standing-rules §6).
"""

import ast
import importlib
import json
import re
import sys
import types
from pathlib import Path

import pytest

import retail_tower_erpnext_connector
from retail_tower_erpnext_connector import hooks

_ROOT = "retail_tower_erpnext_connector"
_SENDER = f"{_ROOT}.connector.health.sender"
_POSTING = f"{_ROOT}.connector.posting"
_POLLER = f"{_POSTING}.poller"
_MISSING = object()
_TOKEN = "rt-connector-secret-token-value"
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
_Z_TIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
_CONTRACT_KEYS = {
	"connectorVersion",
	"backlogIndicator",
	"erpnextReachable",
	"sourceClockAt",
	"acceptedWorkItemKinds",
	"backDatedRole",
	"siteTimezone",
}


class _Logger:
	def __init__(self):
		self.records = []

	def __getattr__(self, level):
		return lambda record: self.records.append((level, record))


class _Settings:
	def __init__(self, base_url="https://dp2.example", token=_TOKEN):
		self.dp2_base_url = base_url
		self._token = token

	def get_password(self, field):
		assert field == "dp2_token"
		return self._token


class _Frappe(types.ModuleType):
	def __init__(
		self,
		settings=None,
		*,
		db_ok=True,
		role=None,
		holders=(),
		user="rt-connector@x",
		role_error=None,
		opening_writer=False,
		drawer_writer=False,
		zone="Africa/Cairo",
	):
		super().__init__("frappe")
		self._logger = _Logger()
		self.logger = lambda name=None: self._logger
		self._settings = settings if settings is not None else _Settings()
		self._holders = holders
		self.get_doc = lambda doctype: self._settings
		self.sql_calls = []

		def _sql(query, *args, **kwargs):
			self.sql_calls.append(query)
			if not db_ok:
				raise RuntimeError("database unavailable")
			return ((1,),)

		self._cache = {}
		self.cache = lambda: types.SimpleNamespace(
			get_value=self._cache.get, set_value=lambda k, v: self._cache.__setitem__(k, v)
		)
		self.db = types.SimpleNamespace(
			sql=_sql,
			get_single_value=self._single_value,
			set_single_value=lambda *a, **k: None,
			commit=lambda: None,
			# RT-1703: the opening write identity (connector/posting/opening_writer.writer_ready)
			get_value=lambda doctype, name, field: (
				1 if (opening_writer or drawer_writer) and doctype == "User" else None
			),
			exists=lambda doctype, filters: (
				doctype == "Has Role"
				and {"RT Opening Writer": opening_writer, "RT Drawer Cash Writer": drawer_writer}[
					filters["role"]
				]
			),
		)
		# RTV-172: the drawer cash identity also needs its Journal Entry rights (drawer_cash_writer.writer_ready).
		self.has_permission = lambda doctype, right, user: drawer_writer
		self.exceptions = types.SimpleNamespace()

		def _zone():
			if isinstance(zone, Exception):
				raise zone
			return zone

		self.utils = types.SimpleNamespace(get_system_timezone=_zone)
		self._role, self._role_error = role, role_error
		self.session = types.SimpleNamespace(user=user)
		self.get_all_calls = []
		self.get_all = self._get_all
		self.writes = []

	def _single_value(self, doctype, field):
		if self._role_error is not None:
			raise self._role_error
		if (doctype, field) == ("Stock Settings", "role_allowed_to_create_edit_back_dated_transactions"):
			return self._role
		return None

	def _get_all(self, doctype, **kwargs):
		self.get_all_calls.append((doctype, kwargs))
		return list(self._holders)

	@property
	def records(self):
		return self._logger.records


class _Requests(types.ModuleType):
	"""A ``requests`` stand-in for the shared ``http_transport.RequestsTransport`` (not installed in CI)."""

	def __init__(self, *, status=200, body=None, error=None):
		super().__init__("requests")
		self.calls = []
		self._status, self._body, self._error = status, body, error

	def Session(self):  # RT-1772: the transport calls through one pooled session
		return self

	cookies = types.SimpleNamespace(set_policy=lambda policy: None)

	def post(self, url, *, json, headers, timeout):
		self.calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
		if self._error is not None:
			raise self._error
		body = self._body if self._body is not None else {"acknowledgedAt": "2026-10-26T09:00:00.000Z"}
		return types.SimpleNamespace(status_code=self._status, headers={}, json=lambda: body)


@pytest.fixture
def load(monkeypatch):
	"""Load the sender (and the posting poller it borrows the transport from) against a stand-in."""
	posting_pkg = importlib.import_module(_POSTING)
	health_pkg = importlib.import_module(f"{_ROOT}.connector.health")
	names = ("frappe", "requests", _SENDER, _POLLER, f"{_POSTING}.frappe_store", f"{_POSTING}.frappe_glue")
	saved = [(sys.modules, n, sys.modules.get(n, _MISSING)) for n in names]
	saved += [
		(vars(posting_pkg), n, vars(posting_pkg).get(n, _MISSING))
		for n in ("poller", "frappe_store", "frappe_glue")
	]
	saved += [(vars(health_pkg), "sender", vars(health_pkg).get("sender", _MISSING))]

	def _load(fake, requests=None):
		sys.modules["frappe"] = fake
		sys.modules["requests"] = requests if requests is not None else _Requests()
		for name in names[2:]:
			sys.modules.pop(name, None)
		return importlib.import_module(_SENDER)

	yield _load
	for namespace, name, value in saved:
		namespace.pop(name, None)
		if value is not _MISSING:
			namespace[name] = value


def _logged_text(fake):
	return json.dumps([record for _level, record in fake.records], default=str)


def _levels(fake):
	return [(level, record["event"]) for level, record in fake.records if level != "debug"]


class TestBeat:
	def test_sends_the_self_reported_fields_over_the_bearer_transport(self, load):
		fake, requests = _Frappe(), _Requests()
		sender = load(fake, requests)
		sender.run_heartbeat()

		assert len(requests.calls) == 1
		call = requests.calls[0]
		assert call["url"] == "https://dp2.example/api/connector/v1/erpnext/health/heartbeat"
		assert call["headers"]["Authorization"] == "Bearer " + _TOKEN
		assert _UUID.match(call["headers"]["X-Request-Id"])
		assert call["timeout"] == (5, 30)
		body = call["json"]
		assert set(body) <= _CONTRACT_KEYS
		assert body["connectorVersion"] == retail_tower_erpnext_connector.__version__
		assert body["erpnextReachable"] is True
		assert _Z_TIME.match(body["sourceClockAt"])
		assert "backlogIndicator" not in body  # no truthful count on the connector side
		assert _levels(fake) == []
		assert fake.sql_calls == ["SELECT 1"]

	def test_it_reports_the_accepted_kinds_from_the_posting_contract(self, load):
		fake, requests = _Frappe(), _Requests()
		load(fake, requests).run_heartbeat()
		assert requests.calls[0]["json"]["acceptedWorkItemKinds"] == [
			"inventory_count",
			"purchase_invoice",
			"purchase_receipt",
			"purchase_return",
			"reversal",
			"sale_post",
			"stock_write_off",
			"supplier_payment",
			"transfer_dispatch",
			"transfer_receive",
		]

	def test_a_site_with_the_opening_write_identity_also_reports_the_opening_kinds(self, load):
		fake, requests = _Frappe(opening_writer=True), _Requests()
		load(fake, requests).run_heartbeat()
		kinds = requests.calls[0]["json"]["acceptedWorkItemKinds"]
		assert {"opening_stock", "opening_ledger"} <= set(kinds) and kinds == sorted(kinds)
		assert "drawer_cash" not in kinds

	def test_a_site_with_the_drawer_cash_write_identity_also_reports_drawer_cash(self, load):
		fake, requests = _Frappe(drawer_writer=True), _Requests()
		load(fake, requests).run_heartbeat()
		kinds = requests.calls[0]["json"]["acceptedWorkItemKinds"]
		assert "drawer_cash" in kinds and "opening_stock" not in kinds and kinds == sorted(kinds)


class TestBackDatedRole:
	"""RT-1427 — the read-only role check; any failure is `unknown`, never `verified`."""

	def _role(self, load, **kwargs):
		fake, requests = _Frappe(**kwargs), _Requests()
		load(fake, requests).run_heartbeat()
		return fake, requests.calls[0]["json"]["backDatedRole"]

	def test_role_present_is_verified(self, load):
		fake, role = self._role(load, role="Stock Backdater", holders=["rt-connector@x", "boss@x"])
		assert role["status"] == "verified"
		assert _Z_TIME.match(role["checkedAt"])
		assert _levels(fake) == []

	def test_role_missing_is_missing(self, load):
		_fake, role = self._role(load, role="Stock Backdater", holders=["boss@x"])
		assert role["status"] == "missing"

	def test_no_role_configured_is_verified_by_erpnexts_rule(self, load):
		fake, role = self._role(load, role=None)
		assert role["status"] == "verified"
		assert fake.get_all_calls == []  # nothing to look up

	def test_a_failing_check_is_unknown_and_the_beat_still_goes_out(self, load):
		fake, requests = _Frappe(role_error=RuntimeError("settings unreadable")), _Requests()
		load(fake, requests).run_heartbeat()
		assert len(requests.calls) == 1
		assert requests.calls[0]["json"]["backDatedRole"]["status"] == "unknown"
		assert requests.calls[0]["json"]["erpnextReachable"] is True

	def test_it_reports_the_sites_time_zone(self, load):
		requests = _Requests()
		load(_Frappe(zone="Africa/Cairo"), requests).run_heartbeat()
		assert requests.calls[0]["json"]["siteTimezone"] == "Africa/Cairo"

	@pytest.mark.parametrize("zone", [None, "", "x" * 65, RuntimeError("settings unreadable")])
	def test_a_zone_it_cannot_send_is_left_out_and_the_beat_still_goes_out(self, load, zone):
		requests = _Requests()
		load(_Frappe(zone=zone), requests).run_heartbeat()
		assert len(requests.calls) == 1
		assert "siteTimezone" not in requests.calls[0]["json"]
		assert requests.calls[0]["json"]["erpnextReachable"] is True

	def test_an_unreadable_zone_is_logged(self, load):
		fake = _Frappe(zone=RuntimeError("settings unreadable"))
		load(fake, _Requests()).run_heartbeat()
		assert ("warning", "connector.heartbeat.site_timezone_unreadable") in _levels(fake)

	def test_a_failing_holder_lookup_is_unknown(self, load):
		fake, requests = _Frappe(role="Stock Backdater"), _Requests()
		fake.get_all = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db gone"))
		load(fake, requests).run_heartbeat()
		assert requests.calls[0]["json"]["backDatedRole"]["status"] == "unknown"

	def test_no_session_user_is_unknown(self, load):
		_fake, role = self._role(load, role="Stock Backdater", holders=["boss@x"], user=None)
		assert role["status"] == "unknown"

	def test_the_check_reads_only(self, load):
		fake, _role = self._role(load, role="Stock Backdater", holders=["boss@x"])
		assert [call[0] for call in fake.get_all_calls] == ["Has Role"]  # a read-only lookup
		assert fake.writes == []

	def test_a_failing_db_probe_reports_unreachable_and_still_beats(self, load):
		fake, requests = _Frappe(db_ok=False), _Requests()
		load(fake, requests).run_heartbeat()
		assert requests.calls[0]["json"]["erpnextReachable"] is False
		assert _levels(fake) == []

	def test_the_token_is_never_logged(self, load):
		fake = _Frappe()
		load(fake, _Requests()).run_heartbeat()
		assert _TOKEN not in _logged_text(fake)

	def test_one_request_id_per_tick(self, load):
		requests = _Requests()
		sender = load(_Frappe(), requests)
		sender.run_heartbeat()
		sender.run_heartbeat()
		ids = [call["headers"]["X-Request-Id"] for call in requests.calls]
		assert len(set(ids)) == 2


class TestFailsQuietly:
	@pytest.mark.parametrize(
		"settings",
		[_Settings(base_url=""), _Settings(token=None), _Settings(token="")],
		ids=["no-base-url", "no-token", "empty-token"],
	)
	def test_an_unconfigured_connector_skips_without_calling(self, load, settings):
		fake, requests = _Frappe(settings), _Requests()
		load(fake, requests).run_heartbeat()
		assert requests.calls == []
		assert _levels(fake) == [("warning", "connector.heartbeat.skipped")]

	def test_a_transport_error_is_logged_scrubbed_and_not_raised(self, load):
		error = ConnectionError("connect failed; Authorization: Bearer " + _TOKEN)
		fake = _Frappe()
		load(fake, _Requests(error=error)).run_heartbeat()
		assert _levels(fake) == [("warning", "connector.heartbeat.failed")]
		record = fake.records[0][1]
		assert record["error_class"] == "ConnectionError"
		assert _UUID.match(record["request_id"])
		assert _TOKEN not in _logged_text(fake)

	def test_401_is_an_operator_error_and_not_raised(self, load):
		fake = _Frappe()
		body = {"error": {"code": "unauthorized", "message": "Unauthorized"}}
		load(fake, _Requests(status=401, body=body)).run_heartbeat()
		# RT-1429: the first refusal also opens the auth circuit, which logs that once; the heartbeat's
		# own line is unchanged.
		assert _levels(fake) == [
			("error", "connector.auth_circuit.opened"),
			("error", "connector.heartbeat.unauthorized"),
		]
		assert fake.records[1][1]["status"] == 401
		assert fake.records[1][1]["code"] == "unauthorized"

	def test_400_is_a_contract_error_and_not_raised(self, load):
		fake = _Frappe()
		body = {"error": {"code": "validation_error", "message": "bad"}}
		load(fake, _Requests(status=400, body=body)).run_heartbeat()
		assert _levels(fake) == [("error", "connector.heartbeat.rejected")]

	@pytest.mark.parametrize("status", [404, 429, 500, 503])
	def test_another_status_is_a_warning_and_not_raised(self, load, status):
		fake = _Frappe()
		load(fake, _Requests(status=status, body={"error": {"code": "system_failure"}})).run_heartbeat()
		assert _levels(fake) == [("warning", "connector.heartbeat.failed")]
		assert fake.records[0][1]["status"] == status

	def test_a_broken_report_is_logged_and_not_raised(self, load, monkeypatch):
		fake, requests = _Frappe(), _Requests()
		sender = load(fake, requests)
		monkeypatch.setattr(sender, "_connector_version", lambda: "")
		sender.run_heartbeat()
		assert requests.calls == []
		assert _levels(fake) == [("warning", "connector.heartbeat.failed")]
		assert fake.records[0][1]["error_class"] == "ValueError"

	def test_a_failing_settings_read_skips(self, load):
		fake = _Frappe()
		sender = load(fake, _Requests())

		def _boom(doctype):
			raise RuntimeError("DocType Connector Settings not found")

		fake.get_doc = _boom
		sender.run_heartbeat()
		assert _levels(fake) == [("warning", "connector.heartbeat.skipped")]


class TestPostingUnaffected:
	def test_the_heartbeat_is_a_separate_job_from_posting(self):
		minute = hooks.scheduler_events["cron"]["* * * * *"]
		assert f"{_SENDER}.run_heartbeat" in minute
		assert f"{_POLLER}.run_posting_poll" in minute
		assert len(minute) == len(set(minute))

	def test_a_failing_heartbeat_does_not_stop_the_posting_tick(self, load, monkeypatch):
		"""Run every job of the per-minute cron in order, as the scheduler would, with DP2's
		heartbeat endpoint down: the heartbeat logs and returns, and the posting tick still pulls."""
		fake = _Frappe()
		sender = load(fake, _Requests(error=ConnectionError("connection refused")))
		poller = importlib.import_module(_POLLER)
		index_guard = importlib.import_module(f"{_POSTING}.index_guard")
		monkeypatch.setattr(
			index_guard, "evaluate", lambda probe: index_guard.GuardResult(ok=True, missing=())
		)
		pages = []
		monkeypatch.setattr(
			poller,
			"_build_posting_path",
			lambda _rid: (types.SimpleNamespace(), lambda item: None, lambda: True),
		)
		monkeypatch.setattr(
			poller.worker,
			"process_page",
			lambda *a, **k: (
				pages.append(1)
				or types.SimpleNamespace(
					posted_count=0,
					rejected_refs=(),
					ack_failed_refs=(),
					degraded=False,
					degraded_message=None,
					cursor="c1",
					next_page_token=None,
				)
			),
		)
		jobs = {
			f"{_SENDER}.run_heartbeat": sender.run_heartbeat,
			f"{_POLLER}.run_posting_poll": poller.run_posting_poll,
		}
		for path in reversed(hooks.scheduler_events["cron"]["* * * * *"]):  # heartbeat first
			if path in jobs:  # the supplier balance poller (RTV-42) is a separate job with its own tests
				jobs[path]()

		assert pages == [1]
		assert ("warning", "connector.heartbeat.failed") in _levels(fake)

	@pytest.mark.parametrize("module", ["posting/poller.py", "posting/worker.py", "bin_view/poller.py"])
	def test_no_poller_imports_the_heartbeat(self, module):
		source = (Path(retail_tower_erpnext_connector.__file__).parent / "connector" / module).read_text()
		for node in ast.walk(ast.parse(source)):
			if isinstance(node, ast.ImportFrom):
				assert "health" not in (node.module or "")
			elif isinstance(node, ast.Import):
				assert all("health" not in alias.name for alias in node.names)


class TestProbeCredential:
	"""RT-1362 S3: one heartbeat with a given credential alone, so the provisioner can tell whether a
	credential still in the PENDING slot is Backend-Core's current one before it replaces it."""

	_PROBE = "rt-connector-probe-" + "z" * 12

	def test_the_probe_authenticates_with_the_given_credential_only_and_returns_the_status(self, load):
		fake, requests = _Frappe(), _Requests(status=401, body={"error": {"code": "unauthorized"}})
		assert load(fake, requests).probe_credential(self._PROBE) == 401
		assert [c["headers"]["Authorization"] for c in requests.calls] == ["Bearer " + self._PROBE]
		assert _TOKEN not in json.dumps(requests.calls) and self._PROBE not in _logged_text(fake)

	def test_an_accepted_probe_is_200(self, load):
		assert load(_Frappe(), _Requests()).probe_credential(self._PROBE) == 200

	def test_no_answer_is_none_and_never_raises(self, load):
		fake = _Frappe()
		assert load(fake, _Requests(error=ConnectionError("down"))).probe_credential(self._PROBE) is None
		assert ("warning", "connector.heartbeat.probe_failed") in _levels(fake)


class _RenewingRequests(_Requests):
	"""Backend-Core asking for a renewal: the beat's answer carries the hint, the renew route answers ``answer``."""

	def __init__(self, status=201, answer=None, *, due=True):
		super().__init__()
		self._renew_status, self._answer, self._due = status, answer, due

	def post(self, url, *, json, headers, timeout):
		self.calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
		if url.endswith("/credential/renew"):
			return types.SimpleNamespace(
				status_code=self._renew_status, headers={}, json=lambda: self._answer
			)
		beat = {"acknowledgedAt": "2026-12-24T18:00:00.000Z"}
		body = {**beat, "credentialRenewalDue": True} if self._due else beat
		return types.SimpleNamespace(status_code=200, headers={}, json=lambda: body)


class TestCredentialRenewal:
	"""RTV-119: a beat whose answer asks for a renewal fetches the replacement and stages it, once per ask."""

	REGISTRATION = "0190f5a4-1111-7aaa-8bbb-000000000002"
	NEW = "-".join(["rtv119", "renewed", "test", "value"])

	def _answer(self, **patch):
		return {
			"credentialId": "0190f5a4-1111-7aaa-8bbb-000000000001",
			"registrationId": self.REGISTRATION,
			"secret": self.NEW,
			"issuedAt": "2026-12-24T18:00:00.000Z",
			"expiresAt": "2027-03-24T18:00:00.000Z",
			**patch,
		}

	def _beat(
		self,
		load,
		monkeypatch,
		requests,
		*,
		registration=REGISTRATION,
		slot=True,
		stored="write",
		beats=1,
		rollback_ok=True,
	):
		fake = _Frappe()
		fake.db.get_single_value = lambda doctype, field: (
			registration if field == "dp2_connector_registration_id" else None
		)
		events = []
		fake.db.commit = lambda: events.append("commit")

		def rollback():
			events.append("rollback")
			if not rollback_ok:
				raise RuntimeError("database gone")

		fake.db.rollback = rollback
		fake.cache = lambda: types.SimpleNamespace(
			get_value=fake._cache.get,
			set_value=lambda key, value, expires_in_sec=None: fake._cache.__setitem__(key, value),
		)
		sender = load(fake, requests)

		def stage(**kwargs):
			events.append(("stage", kwargs))
			if isinstance(stored, Exception):
				raise stored
			return stored

		monkeypatch.setattr(sender.credential_slots, "has_pending_slot", lambda: slot)
		monkeypatch.setattr(sender.credential_slots, "stage_pending", stage)
		reports = []
		monkeypatch.setattr(sender, "capture_tick_error", lambda exc, **tags: reports.append((exc, tags)))
		for _ in range(beats):
			sender.run_heartbeat()
		assert self.NEW not in _logged_text(fake) and _TOKEN not in _logged_text(fake)
		assert all(self.NEW not in str(exc) for exc, _tags in reports)
		return fake, events, reports

	def test_it_asks_with_the_current_credential_stages_the_answer_and_commits(self, load, monkeypatch):
		requests = _RenewingRequests(answer=self._answer())
		fake, events, reports = self._beat(load, monkeypatch, requests)
		beat, renew = requests.calls
		assert beat["url"].endswith("/health/heartbeat")
		assert renew["url"] == "https://dp2.example/api/connector/v1/erpnext/credential/renew"
		assert renew["json"] == {} and renew["headers"]["Authorization"] == "Bearer " + _TOKEN
		assert events == [
			(
				"stage",
				{
					"registration_id": self.REGISTRATION,
					"credential_id": self._answer()["credentialId"],
					"issued_at": self._answer()["issuedAt"],
					"expires_at": self._answer()["expiresAt"],
					"secret": self.NEW,
				},
			),
			"commit",
		]
		assert _levels(fake) == [("info", "connector.credential.renewal_stored")]
		assert reports == []

	def test_it_does_not_ask_unless_the_answer_says_so(self, load, monkeypatch):
		requests = _RenewingRequests(answer=self._answer(), due=False)
		_fake, events, _reports = self._beat(load, monkeypatch, requests)
		assert len(requests.calls) == 1 and events == []

	@pytest.mark.parametrize("site", [{"registration": None}, {"registration": ""}, {"slot": False}])
	def test_a_site_that_cannot_store_it_never_asks(self, load, monkeypatch, site):
		requests = _RenewingRequests(answer=self._answer())
		fake, events, reports = self._beat(load, monkeypatch, requests, **site)
		assert len(requests.calls) == 1 and events == ["rollback"]
		assert _levels(fake) == [("error", "connector.credential.renewal_failed")]
		assert len(reports) == 1

	def test_nothing_issued_is_not_a_failure(self, load, monkeypatch):
		requests = _RenewingRequests(409, {"error": {"code": "renewal_recently_issued", "message": "x"}})
		fake, events, reports = self._beat(load, monkeypatch, requests)
		assert events == [] and reports == []
		assert _levels(fake) == [("info", "connector.credential.renewal_waiting")]

	def test_a_renewal_backend_core_asks_for_and_then_refuses_is_reported(self, load, monkeypatch):
		requests = _RenewingRequests(409, {"error": {"code": "renewal_not_due", "message": "x"}})
		fake, _events, reports = self._beat(load, monkeypatch, requests)
		assert _levels(fake) == [("error", "connector.credential.renewal_failed")]
		assert "renewal_not_due" in fake.records[-1][1]["detail"] and len(reports) == 1

	def test_a_rollback_that_fails_too_does_not_hide_the_failure(self, load, monkeypatch):
		requests = _RenewingRequests(answer=self._answer())
		fake, _events, reports = self._beat(
			load, monkeypatch, requests, stored=RuntimeError("database gone"), rollback_ok=False
		)
		assert _levels(fake) == [
			("error", "connector.credential.renewal_failed"),
			("warning", "connector.credential.renewal_rollback_failed"),
		]
		assert len(reports) == 1

	def test_another_registration_is_never_stored(self, load, monkeypatch):
		requests = _RenewingRequests(
			answer=self._answer(registrationId="0190f5a4-1111-7aaa-8bbb-00000000000f")
		)
		_fake, events, reports = self._beat(load, monkeypatch, requests)
		assert events == ["rollback"] and len(reports) == 1

	@pytest.mark.parametrize("stored", ["stale", RuntimeError("database gone")])
	def test_a_replacement_that_was_not_stored_is_reported(self, load, monkeypatch, stored):
		requests = _RenewingRequests(answer=self._answer())
		fake, events, reports = self._beat(load, monkeypatch, requests, stored=stored)
		assert events[-1] == "rollback" and len(reports) == 1
		assert _levels(fake) == [("error", "connector.credential.renewal_failed")]

	def test_a_renewal_that_keeps_failing_is_reported_once_and_the_beats_go_on(self, load, monkeypatch):
		requests = _RenewingRequests(500, {})
		fake, _events, reports = self._beat(load, monkeypatch, requests, beats=3)
		assert len(requests.calls) == 6 and len(reports) == 1
		assert reports[0][1]["job_name"] == "credential_renewal"
		assert _levels(fake) == [("error", "connector.credential.renewal_failed")] * 3
