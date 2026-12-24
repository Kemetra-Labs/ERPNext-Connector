# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-122: an ERPNext refusal is recognised in the site's language, against a stand-in frappe (no bench)."""

import sys
import types

import pytest

from retail_tower_erpnext_connector.connector.posting.frappe_refusals import failure_comment, refusal_code

# ERPNext 16.51.0 / Frappe 16.52.0, locale/ar.po.
_ARABIC = {
	"Books have been closed till the period ending on {0}": "تم إغلاق الكتب حتى نهاية الفترة في {0}",
	"Valuation Rate required for Item {0} at row {1}": "معدل التقييم مطلوب للبند {0} في الصف {1}",
	"Action Failed": "فشل العمل",
}


class ValidationError(Exception):
	pass


class SiteFrappe(types.ModuleType):
	"""A site that speaks ``lang``; ``comments`` are newest first, ``user_lang`` is each user's language."""

	def __init__(self, lang="ar"):
		super().__init__("frappe")
		self.lang, self.comments, self.user_lang = lang, [], {}
		self.translate = types.ModuleType("frappe.translate")
		self.translate.get_user_lang = lambda user: self.user_lang.get(user, self.lang)

	def _(self, message, lang=None):
		return _ARABIC.get(message, message) if (lang or self.lang) == "ar" else message

	def get_all(self, doctype, filters, fields, order_by):
		assert (doctype, order_by) == ("Comment", "creation desc")
		assert filters == {
			"reference_doctype": "Stock Entry",
			"reference_name": "STE-1",
			"comment_type": "Comment",
		}
		return [{f: c.get(f) for f in fields} for c in self.comments]


@pytest.fixture
def site(monkeypatch):
	fake = SiteFrappe()
	monkeypatch.setitem(sys.modules, "frappe", fake)
	monkeypatch.setitem(sys.modules, "frappe.translate", fake.translate)
	return fake


@pytest.mark.parametrize(
	("name", "code"),
	[
		("BackDatedStockTransaction", "back_dated_permission"),
		("ClosedAccountingPeriod", "closed_period"),
		("FiscalYearError", "closed_period"),
		("PartyFrozen", "closed_period"),
		("StockFreezeError", "closed_period"),
	],
)
def test_a_refusal_with_its_own_class_is_known_whatever_its_message_says(site, name, code):
	assert refusal_code(type(name, (ValidationError,), {})("رسالة")) == code


@pytest.mark.parametrize(
	("message", "code"),
	[
		(
			"تم إغلاق الكتب حتى نهاية الفترة في 31-12-2025</br >لا يمكنك إنشاء/تعديل أي قيود محاسبية حتى هذا التاريخ.",
			"closed_period",
		),
		("معدل التقييم مطلوب للبند شاي 250 جم في الصف 3", "no_valuation_history"),
		("Books have been closed till the period ending on 31-12-2025", "closed_period"),
		("You are not authorized to add or update entries before 31-12-2025", "closed_period"),
		("Account Cash (main) - RT is frozen", "closed_period"),
		("Valuation Rate required for Item TEA at row 3", "no_valuation_history"),
	],
)
def test_a_plain_validation_error_is_known_by_its_message_in_either_language(site, message, code):
	assert refusal_code(ValidationError(message)) == code


def test_another_refusal_is_not_guessed(site):
	assert refusal_code(ValidationError("الكمية مطلوبة للبند شاي")) is None


def test_a_translation_with_no_text_of_its_own_matches_nothing(site, monkeypatch):
	monkeypatch.setitem(_ARABIC, "Account {0} is frozen", "{0}")
	assert refusal_code(ValidationError("anything at all")) is None


def test_the_failure_comment_is_found_in_the_language_of_the_user_the_job_ran_as(site):
	site.lang, site.user_lang = "en", {"writer": "ar"}
	site.comments = [
		{"content": "checked by hand", "owner": "someone"},
		{"content": None, "owner": "someone"},
		{"content": "فشل العمل<br><br>سبب جديد", "owner": "writer"},
		{"content": "Action Failed<br><br>an older reason", "owner": "someone"},
	]
	assert failure_comment("Stock Entry", "STE-1") == "فشل العمل<br><br>سبب جديد"
	site.comments = site.comments[3:]
	assert failure_comment("Stock Entry", "STE-1") == "Action Failed<br><br>an older reason"
	site.comments = []
	assert failure_comment("Stock Entry", "STE-1") is None
