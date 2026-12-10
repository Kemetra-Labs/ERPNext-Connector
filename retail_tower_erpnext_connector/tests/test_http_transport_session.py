# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1772 (PERF-CN-02) — one pooled ``requests.Session`` per transport and a ``(5, 30)`` timeout.

Before: every Backend-Core call (feed page, ack) opened a new TCP+TLS connection, and one scalar 30 s
timeout covered connect and read, so a dead endpoint took 30 s to fail. Now consecutive calls on one
transport go through the same session (``requests`` pools its connections), connect fails in 5 s and a
read still has 30 s. The session stores no cookies, so each request carries the same headers as before.
``requests`` is bench-only, so a stand-in module records the sessions and calls.
"""

import http.cookiejar
import sys
import types

import pytest

from retail_tower_erpnext_connector.connector.http_transport import RequestsTransport


class _Response:
	def __init__(self, status=200, body=None):
		self.status_code = status
		self.headers = {}
		self._body = {"items": []} if body is None else body

	def json(self):
		return self._body

	def raise_for_status(self):
		if self.status_code >= 400:
			raise RuntimeError(f"HTTP {self.status_code}")


class _Session:
	def __init__(self, owner):
		self.owner = owner
		self.calls = []
		self.cookies = types.SimpleNamespace(policy=None)
		self.cookies.set_policy = lambda policy: setattr(self.cookies, "policy", policy)

	def get(self, url, **kwargs):
		self.calls.append(("GET", url, kwargs))
		return _Response()

	def post(self, url, **kwargs):
		self.calls.append(("POST", url, kwargs))
		return _Response(201, {})


class _FakeRequests(types.ModuleType):
	def __init__(self):
		super().__init__("requests")
		self.sessions = []

	def Session(self):
		session = _Session(self)
		self.sessions.append(session)
		return session

	def get(self, *a, **k):  # the module-level helpers open a connection per call: never used now
		raise AssertionError("requests.get bypasses the pooled session")

	def post(self, *a, **k):
		raise AssertionError("requests.post bypasses the pooled session")


@pytest.fixture
def fake_requests(monkeypatch):
	fake = _FakeRequests()
	monkeypatch.setitem(sys.modules, "requests", fake)
	return fake


def test_consecutive_calls_on_one_transport_reuse_one_session(fake_requests):
	t = RequestsTransport("https://dp2.example/", "tok")
	t.get("/feed", params={"limit": 50}, headers={})
	t.post("/ack/1", json={"outcome": "posted"}, headers={})
	t.get("/feed", params={"since": "c1"}, headers={})
	(session,) = fake_requests.sessions
	assert [(m, u) for m, u, _ in session.calls] == [
		("GET", "https://dp2.example/feed"),
		("POST", "https://dp2.example/ack/1"),
		("GET", "https://dp2.example/feed"),
	]


def test_every_call_passes_the_connect_read_timeout_tuple(fake_requests):
	t = RequestsTransport("https://dp2.example", "tok")
	t.get("/feed", params={}, headers={})
	t.post("/ack/1", json={}, headers={})
	(session,) = fake_requests.sessions
	assert [kwargs["timeout"] for _, _, kwargs in session.calls] == [(5, 30), (5, 30)]


def test_each_transport_has_its_own_session(fake_requests):
	RequestsTransport("https://dp2.example", "a").get("/feed", params={}, headers={})
	RequestsTransport("https://dp2.example", "b").get("/feed", params={}, headers={})
	assert len(fake_requests.sessions) == 2


def test_no_session_is_made_before_the_first_call(fake_requests):
	RequestsTransport("https://dp2.example", "tok")
	assert fake_requests.sessions == []


def test_the_session_stores_no_cookies_and_headers_are_unchanged(fake_requests):
	t = RequestsTransport("https://dp2.example", "tok")
	t.get("/feed", params={}, headers={"X-Request-Id": "rid"})
	(session,) = fake_requests.sessions
	policy = session.cookies.policy
	assert isinstance(policy, http.cookiejar.DefaultCookiePolicy)
	cookie = http.cookiejar.Cookie(
		0,
		"__cf_bm",
		"v",
		None,
		False,
		"dp2.example",
		True,
		False,
		"/",
		True,
		True,
		None,
		False,
		None,
		None,
		{},
	)
	request = types.SimpleNamespace(get_full_url=lambda: "https://dp2.example/", unverifiable=False)
	assert policy.set_ok(cookie, request) is False  # nothing is kept from a response
	_, _, kwargs = session.calls[0]
	assert kwargs["headers"] == {"Authorization": "Bearer tok", "X-Request-Id": "rid"}


def test_the_credential_fallback_retries_on_the_same_session(fake_requests, monkeypatch):
	# A refused PENDING falls back to CURRENT within one logical call: both attempts use the pool.
	from retail_tower_erpnext_connector.connector.credential_slots import PendingCredential

	answers = iter([401, 200])
	make_session = fake_requests.Session

	def _session_with_answers():
		session = make_session()

		def _get(url, **kwargs):
			session.calls.append(("GET", url, kwargs))
			return _Response(next(answers))

		session.get = _get
		return session

	fake_requests.Session = _session_with_answers
	t = RequestsTransport(
		"https://dp2.example",
		"current",
		pending=PendingCredential(
			credential_id="c",
			secret="pending",
			issued_at="2026-12-10T00:00:00Z",
			expires_at="2027-01-10T00:00:00Z",
		),
	)
	t.get("/feed", params={}, headers={})
	(session,) = fake_requests.sessions  # the transport made exactly one session for both attempts
	assert [kw["headers"]["Authorization"] for _, _, kw in session.calls] == [
		"Bearer pending",
		"Bearer current",
	]
	assert len(fake_requests.sessions) == 1
