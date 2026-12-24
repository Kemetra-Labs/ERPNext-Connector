# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-119: the credential renewal client. The secret of the answer is never shown by a repr or an error."""

import types

import pytest

from retail_tower_erpnext_connector.connector.health.renewal import (
	RENEW_PATH,
	RenewalClient,
	RenewalError,
	RenewalNotIssued,
	RenewedCredential,
)

# Built at run time, low-entropy: a secret-shaped literal in a commit keeps gitleaks red.
SECRET = "-".join(["rtv119", "renewed", "test", "value"])
ANSWER = {
	"credentialId": "0190f5a4-1111-7aaa-8bbb-000000000001",
	"registrationId": "0190f5a4-1111-7aaa-8bbb-000000000002",
	"secret": SECRET,
	"issuedAt": "2026-12-24T18:00:00.000Z",
	"expiresAt": "2027-03-24T18:00:00.000Z",
}


def _renew(status, body):
	calls = []

	def post(path, *, json, headers):
		calls.append((path, json, headers))
		return types.SimpleNamespace(status=status, headers={}, body=body)

	client = RenewalClient(types.SimpleNamespace(post=post), correlation_id="rid-1")
	return client, calls


def test_it_sends_an_empty_body_and_reads_the_replacement():
	client, calls = _renew(201, ANSWER)
	renewed = client.renew()
	assert calls == [(RENEW_PATH, {}, {"X-Request-Id": "rid-1"})]
	assert renewed == RenewedCredential(
		credential_id=ANSWER["credentialId"],
		registration_id=ANSWER["registrationId"],
		secret=SECRET,
		issued_at=ANSWER["issuedAt"],
		expires_at=ANSWER["expiresAt"],
	)
	assert SECRET not in repr(renewed)


@pytest.mark.parametrize("code", ["renewal_not_due", "renewal_recently_issued"])
def test_a_409_means_nothing_was_issued(code):
	client, _calls = _renew(409, {"error": {"code": code, "message": "x"}})
	with pytest.raises(RenewalNotIssued) as raised:
		client.renew()
	assert (raised.value.status, raised.value.code) == (409, code)


@pytest.mark.parametrize("status", [200, 401, 403, 404, 500])
def test_any_other_status_is_an_error_without_the_body(status):
	client, _calls = _renew(status, ANSWER)
	with pytest.raises(RenewalError) as raised:
		client.renew()
	assert not isinstance(raised.value, RenewalNotIssued)
	assert raised.value.status == status and SECRET not in str(raised.value)


@pytest.mark.parametrize(
	"patch",
	[
		{"credentialId": None},
		{"registrationId": ""},
		{"secret": 7},
		{"issuedAt": "2026-12-24 18:00"},
		{"expiresAt": "soon"},
	],
)
def test_a_malformed_answer_is_an_error_that_shows_no_secret(patch):
	client, _calls = _renew(201, {**ANSWER, **patch})
	with pytest.raises(RenewalError) as raised:
		client.renew()
	assert raised.value.code == "malformed_answer_ValueError"
	assert SECRET not in str(raised.value) and raised.value.__cause__ is None


@pytest.mark.parametrize("body", [{}, None, []])
def test_an_answer_without_the_fields_is_an_error(body):
	client, _calls = _renew(201, body)
	with pytest.raises(RenewalError, match="malformed_answer_KeyError"):
		client.renew()
