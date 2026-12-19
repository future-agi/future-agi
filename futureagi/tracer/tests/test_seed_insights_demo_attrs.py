"""The demo seed's typed attributes (``_insights_demo_attrs``): a number, a
yes/no, a date, a key of more than ten values and one most units lack on
support-agent's facts, and an object and a list on its spans only. Each is a
hash of the unit's place, so the same unit always gets the same values."""

from __future__ import annotations

from collections import Counter
from datetime import date

from tracer.management.commands import _insights_demo_attrs as typed

UNITS = range(4000)


def test_each_value_has_its_type():
    for index in range(200):
        found = typed.fact_attrs("support", index)
        assert isinstance(found["order_value"], float)
        assert typed.ORDER_MIN <= found["order_value"] <= typed.ORDER_MIN + 408
        assert isinstance(found["returning_customer"], bool)
        assert date.fromisoformat(found["account_created"]) >= typed.FIRST_ACCOUNT
        assert found["store_id"] in typed.STORES
        assert set(found) <= set(typed.FACT_KEYS)
        on_spans = typed.span_attrs("support", index)
        assert set(on_spans) == set(typed.SPAN_KEYS)
        assert set(on_spans["customer"]) == {"segment", "region"}
        assert isinstance(on_spans["tags"], list)
        assert set(on_spans["tags"]) <= set(typed.TAGS)


def test_split_rules_have_something_to_show():
    stores = Counter(typed.fact_attrs("support", i)["store_id"] for i in UNITS)
    # More than ten values, a few far more common than the rest.
    assert len(stores) > 10
    assert stores["st-101"] > 3 * stores["st-110"]
    coupons = sum("coupon_code" in typed.fact_attrs("support", i) for i in UNITS)
    # Most units have no coupon: "Not set".
    assert 0.15 * len(UNITS) < coupons < 0.3 * len(UNITS)
    returning = sum(typed.fact_attrs("support", i)["returning_customer"] for i in UNITS)
    assert 0.55 * len(UNITS) < returning < 0.75 * len(UNITS)
    values = sorted(typed.fact_attrs("support", i)["order_value"] for i in UNITS)
    # Quartiles that differ, most orders small.
    q1, q2, q3 = (values[len(values) * k // 4] for k in (1, 2, 3))
    assert q1 < q2 < q3
    assert q2 < typed.ORDER_MIN + typed.ORDER_SPREAD / 2


def test_values_are_fixed_per_unit_and_only_on_support():
    assert typed.fact_attrs("support", 42) == typed.fact_attrs("support", 42)
    assert typed.span_attrs("support", 42) == typed.span_attrs("support", 42)
    assert typed.fact_attrs("coding", 42) == {}
    assert typed.span_attrs("voice", 42) == {}
