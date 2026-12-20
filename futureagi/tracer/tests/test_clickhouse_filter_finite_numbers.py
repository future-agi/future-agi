"""ClickHouse filter number operands: huge or non-finite values are refused."""

import pytest

from tracer.services.clickhouse.query_builders.dashboard import (
    InvalidMetricCombinationError,
    _coerce_numeric_filter_operand,
)
from tracer.services.clickhouse.query_builders.filters import (
    _SPAN_ATTR_TYPE_META,
    ClickHouseFilterBuilder,
    _finite_float,
)

_BAD_NUMBERS = ["1e400", "inf", "-inf", "nan", "9" * 400, 10**400]


@pytest.mark.parametrize("value", _BAD_NUMBERS)
def test_finite_float_refuses_bad_numbers(value):
    with pytest.raises(ValueError):
        _finite_float(value)


def test_finite_float_keeps_ordinary_numbers():
    assert _finite_float("2.5") == 2.5
    assert _finite_float(3) == 3.0


@pytest.mark.parametrize("value", _BAD_NUMBERS)
def test_span_attr_number_coercer_refuses_bad_numbers(value):
    _, coerce = _SPAN_ATTR_TYPE_META["number"]
    with pytest.raises(ValueError):
        coerce(value)
    with pytest.raises(ValueError):
        ClickHouseFilterBuilder._normalize_span_attr_value(
            "between", coerce, [1, value]
        )


def test_span_attr_number_coercer_keeps_ordinary_number():
    _, coerce = _SPAN_ATTR_TYPE_META["number"]
    assert coerce("7") == 7.0


@pytest.mark.parametrize("value", _BAD_NUMBERS)
def test_dashboard_numeric_operand_refuses_bad_numbers(value):
    with pytest.raises(InvalidMetricCombinationError):
        _coerce_numeric_filter_operand(value, "equals", "cost", "equals")
    with pytest.raises(InvalidMetricCombinationError):
        _coerce_numeric_filter_operand([1, value], "contains", "cost", "in")


def test_dashboard_numeric_operand_keeps_ordinary_number():
    assert _coerce_numeric_filter_operand("4", "equals", "cost", "equals") == 4.0
