# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1688 (W10 I-9a, part 2) — the included VAT row on Retail Tower invoices (pure).

* switch off (``vat=None``): every builder output is exactly what it was, and a non-zero ``taxAmount``
  is still refused (RT-1312 F5);
* switch on: one ``On Net Total`` 14% row, included in the rate; line rates and amounts, payments and
  the line total are unchanged; ``taxAmount`` is informational;
* a credit note copies its original's treatment (``vat_from_invoice_rows``);
* the representation check holds ERPNext to exactly the rows sent, and a replay to "none or the one
  included VAT row".

The real tax arithmetic is ERPNext's: ``tests/test_vat_posting_db.py`` proves it on a bench.
"""

import dataclasses

import pytest

from retail_tower_erpnext_connector.connector.posting import builder as b
from retail_tower_erpnext_connector.connector.posting import contracts as c
from retail_tower_erpnext_connector.connector.posting import representation_check as rc
from retail_tower_erpnext_connector.connector.posting import vat_policy as v

from . import test_builder as tb
from . import test_return_builder as trb
from . import test_reversal_builder as trv

VAT = v.VatRow(template="RT VAT 14% included - RT", account="Output VAT 14% - RT", rate="14")
ROW = {
	"charge_type": "On Net Total",
	"account_head": "Output VAT 14% - RT",
	"rate": "14",
	"included_in_print_rate": 1,
	"description": "VAT 14%",
}


def _sale(**kw):
	return b.build_sales_invoice(
		tb._work_item(), uom_for=tb._uom, warehouse_for=tb._warehouse, customer_for=tb._customer, **kw
	)


def _taxed_sale_item(tax_amount="24.56"):
	work_item = tb._work_item()
	line = dataclasses.replace(work_item.sale.lines[0], tax_amount=tax_amount)
	return dataclasses.replace(work_item, sale=dataclasses.replace(work_item.sale, lines=(line,)))


# --- the sale ------------------------------------------------------------------------------------


class TestSale:
	def test_switch_off_builds_exactly_as_before(self):
		doc = _sale()
		assert doc == _sale(vat=None)
		assert "taxes" not in doc and "taxes_and_charges" not in doc

	def test_switch_off_still_refuses_a_taxed_line(self):
		with pytest.raises(b.SaleTaxNotPosted):
			b.build_sales_invoice(
				_taxed_sale_item(), uom_for=tb._uom, warehouse_for=tb._warehouse, customer_for=tb._customer
			)

	def test_switch_on_adds_one_included_row_and_changes_nothing_else(self):
		off, on = _sale(), _sale(vat=VAT)
		assert on["taxes"] == [ROW]
		assert on["taxes_and_charges"] == VAT.template
		assert {k: val for k, val in on.items() if k not in ("taxes", "taxes_and_charges")} == off

	def test_switch_on_takes_tax_amount_as_informational(self):
		doc = b.build_sales_invoice(
			_taxed_sale_item(),
			uom_for=tb._uom,
			warehouse_for=tb._warehouse,
			customer_for=tb._customer,
			vat=VAT,
		)
		assert doc["items"][0]["amount"] == "200.00"
		assert doc["taxes"] == [ROW]

	def test_a_tender_sale_still_pays_the_inclusive_total(self):
		work_item = tb._tendered([{"method": "cash", "amount": "200.00"}])
		doc = b.build_sales_invoice(
			work_item,
			uom_for=tb._uom,
			warehouse_for=tb._warehouse,
			customer_for=tb._customer,
			mode_of_payment_for=tb._mode,
			vat=VAT,
		)
		assert [p["amount"] for p in doc["payments"]] == ["200.00"]
		assert doc["taxes"] == [ROW]


# --- credit notes ----------------------------------------------------------------------------------


class TestCreditNotes:
	def test_a_return_without_vat_is_unchanged(self):
		assert trb._build(trb._return()) == trb._build(trb._return(), vat=None)
		assert "taxes" not in trb._build(trb._return())

	def test_a_return_of_a_vat_sale_carries_the_same_row_with_a_positive_rate(self):
		doc = trb._build(trb._return(), vat=VAT)
		assert doc["taxes"] == [ROW]
		assert doc["is_return"] == 1
		assert doc["items"][0]["amount"] == "-100.00"

	def test_a_return_line_tax_amount_is_informational_with_vat(self):
		line = {"lineRef": trb._A, "quantity": "1", "lineAmount": "100.00", "taxAmount": "12.28"}
		with pytest.raises(trb.rtb.ReturnTaxNotPosted):
			trb._build(trb._return(return_lines=[line]))
		assert trb._build(trb._return(return_lines=[line]), vat=VAT)["taxes"] == [ROW]

	def test_a_void_of_a_vat_sale_carries_the_row(self):
		doc = trv._build(vat=VAT)
		assert doc["taxes"] == [ROW]
		assert "taxes" not in trv._build()


class TestOriginalTreatment:
	def test_no_rows_means_no_vat(self):
		assert v.vat_from_invoice_rows(None, []) is None

	def test_one_included_row_is_copied(self):
		rows = [
			{
				"charge_type": "On Net Total",
				"account_head": "Output VAT 14% - RT",
				"rate": 14.0,
				"included_in_print_rate": 1,
			}
		]
		assert v.vat_from_invoice_rows(VAT.template, rows) == VAT
		assert v.vat_from_invoice_rows(None, rows) == dataclasses.replace(VAT, template=None)

	@pytest.mark.parametrize(
		"rows",
		[
			[{"charge_type": "On Net Total", "account_head": "A", "rate": 14, "included_in_print_rate": 0}],
			[{"charge_type": "Actual", "account_head": "A", "rate": 14, "included_in_print_rate": 1}],
			[
				{"charge_type": "On Net Total", "account_head": "A", "rate": 14, "included_in_print_rate": 1},
				{"charge_type": "On Net Total", "account_head": "B", "rate": 1, "included_in_print_rate": 1},
			],
		],
	)
	def test_any_other_shape_is_refused(self, rows):
		with pytest.raises(v.UnsupportedTaxRows):
			v.vat_from_invoice_rows("T", rows)

	def test_an_enabled_template_with_a_wrong_row_reads_as_no_vat_row(self):
		row = {"charge_type": "On Net Total", "account_head": "A", "rate": 14, "included_in_print_rate": 0}
		assert v.vat_from_template_rows("T", [row]) is None
		assert v.vat_from_template_rows("T", []) is None


# --- representation (RT-378) -----------------------------------------------------------------------


def _persisted(payload, taxes):
	doc = {**payload, "taxes": taxes, "grand_total": "200.00", "ignore_pricing_rule": 1}
	return rc.persisted_from_doc(doc)


class TestRepresentation:
	def test_the_sent_row_is_accepted(self):
		payload = {**_sale(vat=VAT), "company": "RT"}
		expected = rc.expected_from_payload(payload)
		held = [{**ROW, "rate": 14.0}]
		assert rc.check_representation(expected, _persisted(payload, held)) is None

	def test_a_missing_or_other_row_is_a_mismatch(self):
		payload = {**_sale(vat=VAT), "company": "RT"}
		expected = rc.expected_from_payload(payload)
		assert "tax rows" in rc.check_representation(expected, _persisted(payload, []))
		other = [{**ROW, "included_in_print_rate": 0}]
		assert "tax rows" in rc.check_representation(expected, _persisted(payload, other))

	def test_switch_off_still_rejects_any_row(self):
		payload = {**_sale(), "company": "RT"}
		expected = rc.expected_from_payload(payload)
		reason = rc.check_representation(expected, _persisted(payload, [ROW]))
		assert "sent none" in reason

	def test_a_replay_accepts_none_or_the_vat_row_only(self):
		payload = {**_sale(), "company": "RT"}
		expected = rc.expected_from_payload(payload, exempt=frozenset({"taxes"}))
		assert rc.check_representation(expected, _persisted(payload, [])) is None
		assert rc.check_representation(expected, _persisted(payload, [ROW])) is None
		actual = [{**ROW, "charge_type": "Actual"}]
		assert "not a Retail Tower VAT row" in rc.check_representation(expected, _persisted(payload, actual))

	@pytest.mark.parametrize("held", [None, ""])
	def test_a_vat_line_without_an_item_tax_template_is_accepted(self, held):
		payload = {**_sale(vat=VAT), "company": "RT"}
		assert (
			rc.check_representation(rc.expected_from_payload(payload), _with_item_tax(payload, held)) is None
		)

	def test_an_item_tax_template_erpnext_put_on_a_vat_line_is_a_mismatch(self):
		# RTV-106: the total stays equal, only the VAT inside it changes.
		payload = {**_sale(vat=VAT), "company": "RT"}
		reason = rc.check_representation(
			rc.expected_from_payload(payload), _with_item_tax(payload, "Item 5%")
		)
		assert reason.startswith("representation: line 1 item_tax_template 'Item 5%'")

	def test_an_item_tax_template_is_not_compared_on_a_replay(self):
		payload = {**_sale(vat=VAT), "company": "RT"}
		expected = rc.expected_from_payload(payload, exempt=frozenset({"taxes"}))
		assert rc.check_representation(expected, _with_item_tax(payload, "Item 5%")) is None

	def test_an_item_tax_template_is_not_compared_without_a_tax_row(self):
		payload = {**_sale(), "company": "RT"}
		held = _with_item_tax(payload, "Item 5%", taxes=[])
		assert rc.check_representation(rc.expected_from_payload(payload), held) is None


def _with_item_tax(payload, template, taxes=(ROW,)):
	items = [{**item, "item_tax_template": template} for item in payload["items"]]
	return _persisted({**payload, "items": items}, list(taxes))


# --- RTV-134: a line's own VAT category --------------------------------------------------------------

TEMPLATES = {"zero_rated": "RT VAT zero rated - RT", "exempt": "RT VAT exempt - RT"}


def _sale_of(*treatments, kind="sale_post"):
	"""One 200.00 line for each category."""
	work_item = tb._work_item()
	line = work_item.sale.lines[0]
	lines = tuple(
		dataclasses.replace(line, vat_treatment=t, line_name=f"Item {n}") for n, t in enumerate(treatments, 1)
	)
	return dataclasses.replace(work_item, kind=kind, sale=dataclasses.replace(work_item.sale, lines=lines))


def _build(work_item, **kw):
	return b.build_sales_invoice(
		work_item, uom_for=tb._uom, warehouse_for=tb._warehouse, customer_for=tb._customer, **kw
	)


class TestLineTreatment:
	def test_each_line_names_the_template_of_its_category(self):
		doc = _build(_sale_of("standard", "zero_rated", "exempt"), vat=VAT, vat_templates=TEMPLATES)
		assert [i["item_tax_template"] for i in doc["items"]] == ["", *TEMPLATES.values()]
		assert [i["item_tax_rate"] for i in doc["items"]] == [
			"{}",
			'{"Output VAT 14% - RT": "0"}',
			'{"Output VAT 14% - RT": "N/A"}',
		]
		assert doc["taxes"] == [ROW]

	def test_vat_off_ignores_every_category(self):
		plain = _build(_sale_of(None, None, None))
		assert _build(_sale_of("exempt", "other", "unclassified")) == plain

	def test_a_line_without_the_field_posts_as_before(self):
		(item,) = _build(_sale_of(None), vat=VAT, vat_templates=TEMPLATES)["items"]
		assert "item_tax_template" not in item and "item_tax_rate" not in item

	def test_lines_that_cannot_be_posted_are_refused_by_name(self):
		with pytest.raises(v.LineTreatmentNotPostable) as caught:
			_build(_sale_of("standard", "other", "unclassified"), vat=VAT, vat_templates=TEMPLATES)
		text = str(caught.value)
		assert "'Item 2' (other rate)" in text and "'Item 3' (not decided)" in text and "Item 1" not in text

	def test_a_long_refusal_names_five_lines_and_counts_the_rest(self):
		with pytest.raises(v.LineTreatmentNotPostable, match=r"on 7 line.*and 2 more"):
			_build(_sale_of(*["other"] * 7), vat=VAT)

	def test_a_missing_template_is_never_posted_at_another_rate(self):
		with pytest.raises(v.LineTemplateMissing, match="RT VAT exempt"):
			_build(_sale_of("exempt"), vat=VAT, vat_templates={"zero_rated": "x"})

	def test_the_titles_are_the_provisioners(self):
		from retail_tower_erpnext_connector.provisioner import vat as site

		assert v.ITEM_TEMPLATE_TITLES == {
			"zero_rated": site.ZERO_TEMPLATE_TITLE,
			"exempt": site.EXEMPT_TEMPLATE_TITLE,
		}


class TestTemplateMatch:
	@pytest.mark.parametrize(
		("treatment", "row", "right"),
		[
			("zero_rated", {"tax_type": "A", "tax_rate": 0.0, "not_applicable": 0}, True),
			("zero_rated", {"tax_type": "A", "tax_rate": 0.0, "not_applicable": 1}, False),
			("zero_rated", {"tax_type": "A", "tax_rate": 5.0, "not_applicable": 0}, False),
			("zero_rated", {"tax_type": "B", "tax_rate": 0.0, "not_applicable": 0}, False),
			("exempt", {"tax_type": "A", "tax_rate": 0.0, "not_applicable": 1}, True),
			("exempt", {"tax_type": "A", "tax_rate": 0.0, "not_applicable": 0}, False),
		],
	)
	def test_exactly_the_one_row(self, treatment, row, right):
		assert v.item_template_matches(treatment, "A", [row]) is right
		assert v.item_template_matches(treatment, "A", [row, row]) is False
		assert v.item_template_matches(treatment, "A", []) is False


class TestHold:
	def _hold(self, *treatments, required=False, templates=TEMPLATES, kind="sale_post"):
		return v.hold_reason([_sale_of(*treatments, kind=kind)], required=required, templates=templates)

	def test_a_marked_site_holds_a_line_without_the_field(self):
		assert "without a VAT category" in self._hold("standard", None, required=True)
		assert self._hold("standard", None) is None

	def test_a_needed_template_that_is_not_right_holds(self):
		assert "RT VAT exempt" in self._hold("exempt", templates={})
		assert self._hold("exempt") is None

	def test_undecided_and_other_rates_do_not_hold_the_page(self):
		assert self._hold("other", "unclassified", required=True, templates={}) is None

	def test_a_reversal_never_holds(self):
		assert self._hold(None, "exempt", required=True, templates={}, kind="reversal") is None


def _held_with(payload, *rates):
	items = [{**i, "item_tax_rate": r} for i, r in zip(payload["items"], rates, strict=True)]
	doc = {**payload, "items": items, "ignore_pricing_rule": 1, "grand_total": f"{200 * len(items)}.00"}
	return rc.persisted_from_doc(doc)


class TestEffectiveRate:
	STANDARD, ZERO, EXEMPT = (f'{{"Output VAT 14% - RT": {r}}}' for r in ("14.0", "0.0", '"N/A"'))

	def _expected(self):
		doc = _build(_sale_of("standard", "zero_rated", "exempt"), vat=VAT, vat_templates=TEMPLATES)
		payload = {**doc, "company": "RT"}
		return payload, rc.expected_from_payload(payload)

	def test_the_rates_erpnext_writes_are_accepted(self):
		payload, expected = self._expected()
		held = _held_with(payload, self.STANDARD, self.ZERO, self.EXEMPT)
		assert rc.check_representation(expected, held) is None

	@pytest.mark.parametrize(
		("rates", "line"),
		[
			(("ZERO", "ZERO", "EXEMPT"), 1),
			(("STANDARD", "STANDARD", "EXEMPT"), 2),
			(("STANDARD", "ZERO", "ZERO"), 3),
		],
	)
	def test_another_rate_on_a_line_is_a_mismatch(self, rates, line):
		payload, expected = self._expected()
		reason = rc.check_representation(expected, _held_with(payload, *(getattr(self, r) for r in rates)))
		assert reason.startswith(f"representation: line {line} VAT rate")

	def test_a_replay_compares_the_rate_and_not_the_template(self):
		payload, _ = self._expected()
		expected = rc.with_line_tax_rates(
			rc.expected_from_payload(payload, exempt=frozenset({"taxes"})),
			[v.line_tax_rates(t, VAT.account) for t in ("standard", "zero_rated", "unclassified")],
		)
		renamed = {**payload, "items": [{**i, "item_tax_template": "Other"} for i in payload["items"]]}
		assert rc.check_representation(expected, _held_with(renamed, None, self.ZERO, self.STANDARD)) is None
		reason = rc.check_representation(expected, _held_with(renamed, None, self.STANDARD, None))
		assert "line 2 VAT rate 14 is not the sent 0" in reason

	def test_an_unreadable_rate_is_never_equal(self):
		assert v.effective_rate("[1]", "A", "14") != "14"
		assert v.effective_rate("{", "A", "14") != "14"


class TestWire:
	@staticmethod
	def _line(**extra):
		wire = {
			"lineName": "Item A",
			"unitPrice": "1.00",
			"currencyCode": "EGP",
			"quantity": "1",
			"lineAmount": "1.00",
			"unit": "each",
			"erpnextItemRef": {"doctype": "Item", "name": "A"},
			**extra,
		}
		return c.SaleLine.from_wire(wire).vat_treatment

	def test_every_category_of_the_feed_is_read(self):
		assert self._line() is None and self._line(vatTreatment=None) is None
		for name in ("standard", "zero_rated", "exempt", "other", "unclassified"):
			assert self._line(vatTreatment=name) == name

	@pytest.mark.parametrize("value", ["reduced", "", 14, ["exempt"]])
	def test_an_unknown_category_is_refused(self, value):
		with pytest.raises(ValueError, match="vatTreatment"):
			self._line(vatTreatment=value)
