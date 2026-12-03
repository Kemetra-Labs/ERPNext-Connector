# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1688 (W10 I-9a) — the VAT 14% step: the frappe-free plan/diff of ``vat.plan``. The site-side
apply runs on a real bench in ``tests/test_provisioner_vat_db.py``."""

from dataclasses import replace

import pytest

from retail_tower_erpnext_connector.provisioner import site_ops, vat

COMPANY = "Example Trading Co"
PARENT = "Duties and Taxes - ETC"
ACCOUNT = "Output VAT 14% - ETC"
SALES = "RT VAT 14% included - ETC"
EXEMPT = "RT VAT exempt - ETC"
INPUT = "Input VAT 14% - ETC"
PURCHASE = "RT VAT 14% purchase - ETC"


def _complete(*, on: bool = False) -> vat.Observed:
	"""A site that already holds the current version exactly, with the switch ``on`` or off."""
	return vat.Observed(
		company=COMPANY,
		parent_account=PARENT,
		account=ACCOUNT,
		account_is_tax=True,
		sales_template=SALES,
		sales_rows=vat.wanted_sales_rows(ACCOUNT),
		sales_template_disabled=not on,
		exempt_template=EXEMPT,
		exempt_rows=vat.wanted_exempt_rows(ACCOUNT),
		input_account=INPUT,
		input_account_is_tax=True,
		purchase_template=PURCHASE,
		purchase_rows=vat.wanted_purchase_rows(INPUT),
	)


def _kinds(actions):
	return [str(a) for a in actions]


# --- the wanted shape ------------------------------------------------------------------------------


def test_the_sales_row_is_14_percent_included_on_net_total():
	(row,) = vat.wanted_sales_rows(ACCOUNT)
	assert row == vat.TaxRow("On Net Total", ACCOUNT, "14", True)


def test_the_purchase_row_is_14_percent_on_net_total_and_not_included():
	# A supplier's cost is net of VAT: the Input VAT row is added on top, never taken out of the cost.
	(row,) = vat.wanted_purchase_rows(INPUT)
	assert row == vat.TaxRow("On Net Total", INPUT, "14", False)


def test_the_exempt_template_is_zero_rate_on_the_same_account():
	assert vat.wanted_exempt_rows(ACCOUNT) == ((ACCOUNT, "0"),)


@pytest.mark.parametrize(
	("value", "expected"), [(14, "14"), (14.0, "14"), ("14.000000000", "14"), ("0.0", "0"), ("x", "x")]
)
def test_rates_are_compared_as_exact_decimals(value, expected):
	assert vat.normalise_rate(value) == expected


# --- plan ------------------------------------------------------------------------------------------


def test_a_bare_site_gets_every_piece_in_apply_order_and_the_switch_only_when_asked():
	bare = vat.Observed(company=COMPANY, parent_account=PARENT)
	assert _kinds(vat.plan(bare)) == [
		"create_account:Output VAT 14%",
		"create_sales_template:RT VAT 14% included",
		"create_exempt_template:RT VAT exempt",
		"create_input_account:Input VAT 14%",
		"create_purchase_template:RT VAT 14% purchase",
	]
	assert _kinds(vat.plan(bare, registered=False)) == _kinds(vat.plan(bare))  # created disabled
	assert _kinds(vat.plan(bare, registered=True))[-1] == "enable_sales_template:RT VAT 14% included"


@pytest.mark.parametrize("on", [True, False])
def test_a_complete_site_plans_nothing_for_the_same_switch(on):
	assert vat.plan(_complete(on=on)) == []
	assert vat.plan(_complete(on=on), registered=on) == []


def test_the_switch_turns_on_and_off():
	assert _kinds(vat.plan(_complete(on=False), registered=True)) == [
		"enable_sales_template:RT VAT 14% included"
	]
	assert _kinds(vat.plan(_complete(on=True), registered=False)) == [
		"disable_sales_template:RT VAT 14% included"
	]


def test_inspect_never_flips_the_tenants_choice():
	assert vat.plan(_complete(on=True), registered=None) == []


def test_a_drifted_account_is_repaired_not_recreated():
	assert _kinds(vat.plan(replace(_complete(), account_is_tax=False))) == [f"set_account:{ACCOUNT}"]


@pytest.mark.parametrize(
	"rows",
	[
		(),
		(vat.TaxRow("On Net Total", ACCOUNT, "14", False),),  # not included: would add 14% on top
		(vat.TaxRow("On Net Total", ACCOUNT, "15", True),),
		(vat.TaxRow("Actual", ACCOUNT, "14", True),),
		(vat.TaxRow("On Net Total", "Other - ETC", "14", True),),
		(*vat.wanted_sales_rows(ACCOUNT), vat.TaxRow("On Net Total", ACCOUNT, "1", True)),
	],
)
def test_any_other_sales_row_set_is_reset(rows):
	assert _kinds(vat.plan(replace(_complete(), sales_rows=rows))) == [f"set_sales_rows:{SALES}"]


def test_a_drifted_exempt_template_is_reset():
	drifted = replace(_complete(), exempt_rows=((ACCOUNT, "5"),))
	assert _kinds(vat.plan(drifted)) == [f"set_exempt_rows:{EXEMPT}"]


def test_a_version_1_site_gets_only_the_purchase_side():
	v1 = replace(
		_complete(), input_account=None, input_account_is_tax=False, purchase_template=None, purchase_rows=()
	)
	assert _kinds(vat.plan(v1)) == [
		"create_input_account:Input VAT 14%",
		"create_purchase_template:RT VAT 14% purchase",
	]


def test_a_drifted_input_account_is_repaired_not_recreated():
	assert _kinds(vat.plan(replace(_complete(), input_account_is_tax=False))) == [
		f"set_input_account:{INPUT}"
	]


@pytest.mark.parametrize(
	"rows",
	[
		(),
		(vat.TaxRow("On Net Total", INPUT, "14", True),),  # included: would take VAT out of the stock cost
		(vat.TaxRow("drift:On Net Total", INPUT, "14", False),),  # Deduct, or not on the Total
		(vat.TaxRow("On Net Total", ACCOUNT, "14", False),),  # on the Output VAT account
	],
)
def test_any_other_purchase_row_set_is_reset(rows):
	assert _kinds(vat.plan(replace(_complete(), purchase_rows=rows))) == [f"set_purchase_rows:{PURCHASE}"]


def test_an_input_account_under_another_group_fails_closed():
	with pytest.raises(vat.VatPlanError, match="Current Assets"):
		vat.plan(replace(_complete(), input_account_parent="Current Assets - ETC"))


def test_an_account_under_another_group_fails_closed():
	elsewhere = replace(_complete(), account_parent="Current Liabilities - ETC")
	with pytest.raises(vat.VatPlanError, match="Current Liabilities"):
		vat.plan(elsewhere)
	placed = replace(_complete(), account_parent=PARENT)
	assert vat.plan(placed) == []


def test_a_company_without_duties_and_taxes_fails_closed():
	with pytest.raises(vat.VatPlanError, match="Duties and Taxes"):
		vat.plan(vat.Observed(company=COMPANY))


# --- the request -----------------------------------------------------------------------------------


@pytest.mark.parametrize("args", [{}, {"registered": "yes"}, {"registered": 1}, {"registered": None}])
def test_ensure_vat_refuses_a_missing_or_non_boolean_switch(args):
	with pytest.raises(site_ops.OpError) as caught:
		site_ops.run({"op": "ensure_vat", "args": args})
	assert caught.value.error_class == "permanently_rejected"


@pytest.mark.parametrize("value", [True, False])
def test_registered_arg_accepts_only_booleans(value):
	assert vat.registered_arg({"registered": value}) is value
