# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-42 — the supplier balance wire shapes, the pure report builder and the feed client (no frappe)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from retail_tower_erpnext_connector.connector.supplier_balance import contracts as c
from retail_tower_erpnext_connector.connector.supplier_balance import reader, transport

REF = "11111111-1111-4111-8111-111111111111"
SUPPLIER = "22222222-2222-4222-8222-222222222222"
INVOICE = "supplier_invoice:33333333-3333-4333-8333-333333333333"
RETURN = "supplier_return:44444444-4444-4444-8444-444444444444"
NOW = "2026-12-23T10:00:00.000Z"


def request_wire(**kw) -> dict:
	return {
		"requestRef": REF,
		"requestedAt": "2026-12-23T09:59:30.000Z",
		"expiresAt": "2026-12-23T10:05:00.000Z",
		"currencyCode": "EGP",
		"maxRows": 10,
		**kw,
	}


def request(**kw) -> c.SupplierBalanceRequest:
	return c.SupplierBalanceRequest.from_wire(request_wire(**kw))


class _Source:
	def __init__(self, currency="EGP", open_currency="EGP"):
		self._currency = currency
		self.open = [
			reader.RawDocument("retail-tower", INVOICE, "PINV-1", Decimal("99.750000000"), open_currency),
			reader.RawDocument("retail-tower", RETURN, "PINV-2", Decimal("-19.950000000"), open_currency),
		]
		self.limits = []
		self.books_read = 0

	def currency(self):
		return self._currency

	def open_documents(self, limit):
		self.limits.append(limit)
		return self.open[:limit]

	def cancelled_documents(self, limit):
		return [c.CancelledDocument("retail-tower", INVOICE.replace("3333-", "5555-"), "PINV-3")][:limit]

	def supplier_totals(self, limit):
		return [c.SupplierTotal(SUPPLIER, Decimal("1200.000000000"))][:limit]

	immutable = False

	def books(self, with_checks=False):
		self.books_read += 1
		years = ((date(2027, 1, 1), date(2027, 12, 31)),)
		return c.Books(False, years, self.immutable if with_checks else None)

	def opening_documents(self, source_system):
		return (
			c.OpeningDocument(f"opening_stock:{REF}", "Stock Reconciliation", source_system, "submitted"),
		)


class TestRequest:
	def test_parses_and_ignores_an_added_field(self):
		parsed = request(later="x")
		assert (parsed.request_ref, parsed.max_rows, parsed.currency_code) == (REF, 10, "EGP")
		assert parsed.expires_at == datetime(2026, 12, 23, 10, 5, tzinfo=UTC)

	@pytest.mark.parametrize(
		"bad",
		[
			{"maxRows": 0},
			{"maxRows": 10001},
			{"maxRows": True},
			{"expiresAt": "2026-12-23T10:05:00"},
			{"requestRef": ""},
		],
	)
	def test_a_malformed_request_is_refused(self, bad):
		with pytest.raises(ValueError):
			request(**bad)


class TestReport:
	def test_the_whole_reading_in_the_contract_shape(self):
		assert reader.build_report(_Source(), request(), read_at=NOW).to_wire() == {
			"outcome": "completed",
			"currencyCode": "EGP",
			"readAt": NOW,
			"openDocuments": [
				{
					"sourceSystem": "retail-tower",
					"externalId": INVOICE,
					"documentName": "PINV-1",
					"outstandingAmount": "99.75",
				},
				{
					"sourceSystem": "retail-tower",
					"externalId": RETURN,
					"documentName": "PINV-2",
					"outstandingAmount": "-19.95",
				},
			],
			"cancelledDocuments": [
				{
					"sourceSystem": "retail-tower",
					"externalId": INVOICE.replace("3333-", "5555-"),
					"documentName": "PINV-3",
				}
			],
			"suppliers": [{"supplierRef": SUPPLIER, "ledgerBalance": "1200"}],
		}

	def test_exactly_the_most_rows_is_complete_and_one_more_is_too_large(self):
		assert (
			reader.build_report(_Source(), request(maxRows=4), read_at=NOW).to_wire()["outcome"]
			== "completed"
		)
		assert reader.build_report(_Source(), request(maxRows=3), read_at=NOW).to_wire() == {
			"outcome": "failed",
			"failureCode": "result_too_large",
			"observedAt": NOW,
		}

	def test_every_list_is_read_with_one_row_more_than_allowed(self):
		source = _Source()
		reader.build_report(source, request(maxRows=4), read_at=NOW)
		assert source.limits == [5]

	@pytest.mark.parametrize("source", [_Source(currency="USD"), _Source(open_currency="USD")])
	def test_another_currency_is_never_reported(self, source):
		with pytest.raises(reader.CurrencyMismatch):
			reader.build_report(source, request(), read_at=NOW)

	@pytest.mark.parametrize(
		"value, text",
		[
			("100.000000000", "100"),
			("0.010000000", "0.01"),
			("-5.5", "-5.5"),
			("1E+2", "100"),
			("0.000000001", "0.000000001"),
		],
	)
	def test_amounts_are_plain_decimals(self, value, text):
		assert c.amount(Decimal(value)) == text


BOOKS_WIRE = {"history": "none", "fiscalYears": [{"startDate": "2027-01-01", "endDate": "2027-12-31"}]}


class TestBooks:
	@pytest.mark.parametrize(
		"asked, expected", [({}, False), ({"includeBooks": False}, False), ({"includeBooks": True}, True)]
	)
	def test_only_a_clear_yes_asks_for_them(self, asked, expected):
		assert request(**asked).include_books is expected

	def test_both_reports_carry_them_only_when_read(self):
		books = _Source().books()
		assert books.to_wire() == BOOKS_WIRE
		assert c.Books(True, ()).to_wire() == {"history": "present", "fiscalYears": []}
		failed = c.FailedSupplierBalanceReport("read_failed", NOW, books)
		assert failed.to_wire()["books"] == BOOKS_WIRE
		assert "books" not in c.FailedSupplierBalanceReport("read_failed", NOW).to_wire()
		assert "books" not in reader.build_report(_Source(), request(), read_at=NOW).to_wire()

	def test_no_more_years_than_the_contract_takes_newest_first(self):
		years = tuple((date(y, 1, 1), date(y, 12, 31)) for y in range(2150, 2020, -1))
		wire = c.Books(False, years).to_wire()["fiscalYears"]
		assert (len(wire), wire[0]["startDate"], wire[-1]["startDate"]) == (100, "2150-01-01", "2051-01-01")

	@pytest.mark.parametrize(
		"history, years",
		[
			(None, ()),
			(1, ()),
			(False, ((None, date(2027, 12, 31)),)),
			(False, (("2027-01-01", "2027-12-31"),)),
		],
	)
	def test_a_value_the_contract_does_not_know_is_an_error(self, history, years):
		with pytest.raises(ValueError):
			c.Books(history, years)


OPENING = "opening_ledger:55555555-5555-4555-8555-555555555555"


class TestOpeningDocuments:
	@pytest.mark.parametrize(
		"asked, expected",
		[
			({}, None),
			({"openingSourceSystem": "retail-tower"}, "retail-tower"),
			({"openingSourceSystem": 1}, None),
		],
	)
	def test_only_a_named_source_asks_for_them(self, asked, expected):
		assert request(**asked).opening_source_system == expected

	def test_nothing_found_and_not_known_are_told_apart(self):
		assert "openingDocuments" not in c.FailedSupplierBalanceReport("read_failed", NOW).to_wire()
		none = c.FailedSupplierBalanceReport("read_failed", NOW, None, ())
		assert none.to_wire()["openingDocuments"] == []

	def test_the_contract_shape(self):
		doc = c.OpeningDocument(f"{OPENING}#journal", "Journal Entry", "JV-1", "draft")
		assert doc.to_wire() == {
			"externalId": f"{OPENING}#journal",
			"doctype": "Journal Entry",
			"name": "JV-1",
			"state": "draft",
		}

	@pytest.mark.parametrize(
		"key", [OPENING, f"{OPENING}#receivable:R1", "opening_stock:1", f"x{OPENING}#journal"]
	)
	def test_an_unknown_reference_is_an_error_and_not_skipped(self, key):
		with pytest.raises(ValueError):
			c.OpeningDocument(key, "Journal Entry", "JV-1", "draft")


class _Response:
	def __init__(self, status, body=None, headers=None):
		self.status, self.body, self.headers = status, body or {}, headers or {}


class _HttpError(Exception):
	def __init__(self, status):
		super().__init__(str(status))
		self.response = type("R", (), {"status_code": status})()


class _Http:
	def __init__(self, get=None, post=None):
		self._get, self._post, self.posts = get, post, []

	def get(self, path, *, params, headers):
		self.got = (path, params, headers)
		if isinstance(self._get, Exception):
			raise self._get
		return self._get

	def post(self, path, *, json, headers):
		self.posts.append((path, json, headers))
		return self._post


def _client(**kw):
	http = _Http(**kw)
	return transport.SupplierBalanceClient(http, correlation_id="corr"), http


class TestClient:
	def test_pulls_the_open_request(self):
		client, http = _client(get={"items": [request_wire()]})
		assert client.pull_request() == request()
		assert http.got == (
			"/api/connector/v1/erpnext/supplier-balance-requests",
			{},
			{"X-Request-Id": "corr"},
		)

	def test_nothing_wanted_and_a_feed_not_served_yet_are_both_quiet(self):
		assert _client(get={"items": []})[0].pull_request() is None
		assert _client(get=_HttpError(404))[0].pull_request() is None

	def test_another_error_on_the_pull_is_raised(self):
		with pytest.raises(_HttpError):
			_client(get=_HttpError(500))[0].pull_request()

	def test_the_report_carries_the_contract_key(self):
		client, http = _client(post=_Response(201))
		assert client.report(REF, {"a": 1}).outcome == transport.RECORDED
		((path, body, headers),) = http.posts
		assert path == f"/api/connector/v1/erpnext/supplier-balance-requests/{REF}/report"
		assert body == {"a": 1}
		assert headers == {"X-Request-Id": "corr", "Idempotency-Key": f"supbal-{REF}"}

	@pytest.mark.parametrize(
		"status, outcome",
		[(200, "recorded"), (400, "invalid"), (404, "settled"), (409, "settled"), (413, "too_large")],
	)
	def test_definite_answers(self, status, outcome):
		client, _ = _client(post=_Response(status, {"error": {"code": "some_code"}}))
		result = client.report(REF, {})
		assert (result.outcome, result.code) == (outcome, "some_code")

	@pytest.mark.parametrize("status", [425, 503])
	def test_busy_carries_the_pause(self, status):
		client, _ = _client(
			post=_Response(status, {"error": "idempotency_in_progress"}, {"retry-after": "3"})
		)
		assert client.report(REF, {}) == transport.ReportResult("busy", "", 3)
		client, _ = _client(post=_Response(status))
		assert client.report(REF, {}).retry_after_s == 2

	def test_an_unexpected_status_raises(self):
		with pytest.raises(RuntimeError):
			_client(post=_Response(500))[0].report(REF, {})
