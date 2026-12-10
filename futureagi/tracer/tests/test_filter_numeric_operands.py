"""Number filter operands: an oversized number is refused, not raised."""

import pytest

from tracer.utils.filters import FilterEngine


@pytest.mark.parametrize(
    "op,value",
    [
        ("greater_than", 10**400),
        ("equals", -(10**400)),
        ("between", [0, 10**400]),
        ("not_between", [10**400, 1]),
    ],
)
def test_oversized_number_operand_is_refused(op, value):
    assert FilterEngine._numeric_filter_operands(op, value) is None


def test_ordinary_number_operands_are_returned():
    assert FilterEngine._numeric_filter_operands("equals", "3") == [3.0]
    assert FilterEngine._numeric_filter_operands("between", [1, 2]) == [1.0, 2.0]


_BAD_NUMBERS = ["1e400", "inf", "-inf", "nan", "9" * 400, 10**400]


@pytest.mark.parametrize("value", _BAD_NUMBERS)
def test_non_finite_operands_are_refused(value):
    assert FilterEngine._numeric_filter_operands("equals", value) is None
    assert FilterEngine._numeric_filter_operands("between", [1, value]) is None


@pytest.mark.parametrize("value", _BAD_NUMBERS)
@pytest.mark.parametrize("op", ["equals", "greater_than"])
def test_shared_validator_refuses_bad_numbers(op, value):
    assert FilterEngine._validate_and_convert_filter_value(value, "number", op) == (
        False,
        None,
    )
    assert FilterEngine._validate_and_convert_filter_value(
        [1, value], "number", "between"
    ) == (False, None)


def test_shared_validator_keeps_ordinary_numbers():
    assert FilterEngine._validate_and_convert_filter_value(
        "2.5", "number", "equals"
    ) == (True, 2.5)
    assert FilterEngine._validate_and_convert_filter_value(
        [1, "3"], "number", "between"
    ) == (True, [1.0, 3.0])


def _number_filter(column_id, filter_op, filter_value, col_type="SYSTEM_METRIC"):
    return {
        "column_id": column_id,
        "filter_config": {
            "col_type": col_type,
            "filter_type": "number",
            "filter_op": filter_op,
            "filter_value": filter_value,
        },
    }


@pytest.mark.parametrize("value", _BAD_NUMBERS)
def test_system_metric_sql_filter_refuses_bad_numbers(value):
    for op, operand in (("equals", value), ("between", [1, value])):
        sql, params = FilterEngine.get_sql_filter_conditions_for_system_metrics(
            [_number_filter("avg_latency", op, operand)], "SELECT 1 WHERE x = 1"
        )
        assert sql == "SELECT 1 WHERE x = 1"
        assert params == []


def test_system_metric_sql_filter_keeps_ordinary_number():
    sql, params = FilterEngine.get_sql_filter_conditions_for_system_metrics(
        [_number_filter("avg_latency", "greater_than", 5)], "SELECT 1 WHERE x = 1"
    )
    assert "os.latency_ms > %s" in sql
    assert params == ["5"]


@pytest.mark.parametrize("value", _BAD_NUMBERS + [1e14, 10**14])
def test_duration_filter_refuses_unrepresentable_values(value):
    q = FilterEngine.get_filter_conditions_for_system_metrics(
        [_number_filter("duration", "greater_than", value)]
    )
    assert not q


def test_duration_filter_keeps_ordinary_value():
    q = FilterEngine.get_filter_conditions_for_system_metrics(
        [_number_filter("duration", "greater_than", 5)]
    )
    assert q


@pytest.mark.parametrize("value", _BAD_NUMBERS)
@pytest.mark.parametrize("op", ["equals", "between", "not_between"])
def test_observe_eval_number_filter_refuses_bad_numbers(op, value):
    operand = [1, value] if "between" in op else value
    q = FilterEngine.get_filter_conditions_for_non_system_metrics(
        [_number_filter("metric-id", op, operand, col_type="EVAL_METRIC")]
    )
    assert not q


def test_observe_eval_number_filter_keeps_ordinary_number():
    q = FilterEngine.get_filter_conditions_for_non_system_metrics(
        [_number_filter("metric-id", "between", [1, 5], col_type="EVAL_METRIC")]
    )
    assert q
