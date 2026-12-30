"""Contract guards for the bounded typed-Map span-attribute path."""

from __future__ import annotations

from datetime import datetime

import pytest
from rest_framework import serializers

from tracer.serializers.filters import FilterListField

PROJECT_ID = "00000000-0000-4000-8000-000000000001"
START = datetime(2026, 1, 1)
END = datetime(2026, 2, 1)


def _time_filter() -> dict:
    return {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [START.isoformat(), END.isoformat()],
        },
    }


def _attribute_filter(
    *,
    filter_type: str = "text",
    filter_op: str = "equals",
    filter_value: object = "Rejected",
    key: str = "final_status",
) -> dict:
    return {
        "column_id": key,
        "filter_config": {
            "col_type": "SPAN_ATTRIBUTE",
            "filter_type": filter_type,
            "filter_op": filter_op,
            "filter_value": filter_value,
        },
    }


@pytest.mark.parametrize(
    "filter_type,filter_value",
    [("text", "ok"), ("number", "12.5"), ("boolean", True)],
)
def test_serializer_accepts_only_supported_scalar_span_attribute_values(
    filter_type: str, filter_value: object
) -> None:
    validated = FilterListField().run_validation(
        [
            _attribute_filter(
                filter_type=filter_type,
                filter_value=filter_value,
            )
        ]
    )

    assert validated[0]["filter_config"]["filter_type"] == filter_type


@pytest.mark.parametrize(
    "filter_op,filter_value,expected",
    [
        ("equals", "12.5", 12.5),
        ("between", ["-1.25", 3], [-1.25, 3.0]),
    ],
)
def test_serializer_coerces_finite_number_span_attribute_values(
    filter_op: str,
    filter_value: object,
    expected: object,
) -> None:
    validated = FilterListField().run_validation(
        [
            _attribute_filter(
                filter_type="number",
                filter_op=filter_op,
                filter_value=filter_value,
            )
        ]
    )

    assert validated[0]["filter_config"]["filter_value"] == expected


@pytest.mark.parametrize(
    "filter_op,filter_value",
    [
        pytest.param("equals", True, id="bool"),
        pytest.param("equals", "nan", id="nan-string"),
        pytest.param("equals", "Infinity", id="inf-string"),
        pytest.param("equals", 10**400, id="overflowing-int"),
        pytest.param("between", [1, False], id="bool-in-range"),
        pytest.param("between", [0, "-Infinity"], id="inf-in-range"),
    ],
)
def test_serializer_rejects_nonfinite_bool_and_overflowing_span_numbers(
    filter_op: str,
    filter_value: object,
) -> None:
    with pytest.raises(serializers.ValidationError, match="finite numbers"):
        FilterListField().run_validation(
            [
                _attribute_filter(
                    filter_type="number",
                    filter_op=filter_op,
                    filter_value=filter_value,
                )
            ]
        )


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_serializer_json_boundary_rejects_native_nonfinite_numbers(
    value: float,
) -> None:
    with pytest.raises(serializers.ValidationError):
        FilterListField().run_validation(
            [_attribute_filter(filter_type="number", filter_value=value)]
        )


@pytest.mark.parametrize(
    "filter_type,filter_op,filter_value",
    [
        ("array", "contains", "value"),
        ("text", "equals", {"nested": True}),
        ("text", "in", [["nested"]]),
        ("text", "equals", None),
        ("number", "equals", True),
        ("boolean", "equals", "true"),
    ],
)
def test_serializer_cleanly_rejects_structured_null_or_wrong_scalar_types(
    filter_type: str,
    filter_op: str,
    filter_value: object,
) -> None:
    with pytest.raises(serializers.ValidationError):
        FilterListField().run_validation(
            [
                _attribute_filter(
                    filter_type=filter_type,
                    filter_op=filter_op,
                    filter_value=filter_value,
                )
            ]
        )


_METADATA_SCALAR_CASES = [
    pytest.param(
        "metadata.retry_count",
        "number",
        "greater_than",
        2,
        "span_attr_num[%(latest_filter_key_0)s] > %(latest_filter_param_0)s",
        {"latest_filter_param_0": 2.0},
        id="number-greater-than",
    ),
    pytest.param(
        "metadata.retry_count",
        "number",
        "between",
        [1, 5],
        "span_attr_num[%(latest_filter_key_0)s] BETWEEN "
        "%(latest_filter_param_0_low)s AND %(latest_filter_param_0_high)s",
        {"latest_filter_param_0_low": 1.0, "latest_filter_param_0_high": 5.0},
        id="number-between",
    ),
    pytest.param(
        "metadata.retry_count",
        "number",
        "equals",
        3,
        "span_attr_num[%(latest_filter_key_0)s] = %(latest_filter_param_0)s",
        {"latest_filter_param_0": 3.0},
        id="number-equals",
    ),
    pytest.param(
        "metadata.vip",
        "boolean",
        "equals",
        True,
        "span_attr_bool[%(latest_filter_key_0)s] = %(latest_filter_param_0)s",
        {"latest_filter_param_0": 1},
        id="boolean-equals",
    ),
]


