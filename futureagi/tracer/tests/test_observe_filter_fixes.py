"""Regression tests for Observe trace output, environment/release, and thumbs filters."""

from __future__ import annotations


import pytest

from tracer.services.trajectdb.writers.adapter import (
    extract_environment,
    extract_release,
)
from tracer.services.trajectdb.query_builders.filters import ClickHouseFilterBuilderV2


def _trace_filter(
    col_id: str, op: str, value, *, col_type: str = "SYSTEM_METRIC", ftype: str = "text"
):
    return [
        {
            "column_id": col_id,
            "filter_config": {
                "col_type": col_type,
                "filter_type": ftype,
                "filter_op": op,
                "filter_value": value,
            },
        }
    ]


def test_output_equals_filter_targets_normalized_output_column():
    builder = ClickHouseFilterBuilderV2(query_mode="trace")
    where_sql, params = builder.translate(
        _trace_filter("output", "equals", "lighthouse-birch")
    )

    assert "JSONExtractString(output)" in where_sql
    assert "attrs_string['output']" not in where_sql
    assert "lighthouse-birch" in params.values()


def test_output_is_null_and_is_not_null_filter_handles_empty_json_string():
    b_null = ClickHouseFilterBuilderV2(query_mode="span")
    sql_null, _ = b_null.translate(_trace_filter("output", "is_null", None))
    assert "output IS NULL OR output = ''" in sql_null

    b_not_null = ClickHouseFilterBuilderV2(query_mode="span")
    sql_not_null, _ = b_not_null.translate(_trace_filter("output", "is_not_null", None))
    assert "output IS NOT NULL AND output != ''" in sql_not_null


@pytest.mark.parametrize(
    "needle",
    ['say "hi"', "line1\nline2", r"a\b", "a<b>c", "a&b", "café", "a/b", "/v1/chat"],
)
def test_input_output_filters_skip_raw_prefilter_for_escape_sensitive_needles(needle):
    where_sql, params = ClickHouseFilterBuilderV2(query_mode="span").translate(
        _trace_filter("input", "contains", needle)
    )
    assert "positionCaseInsensitive(" not in where_sql
    assert "JSONType(input)" in where_sql
    assert needle in params.values()


@pytest.mark.parametrize("op", ["not_contains", "not_equals"])
def test_input_output_negative_filters_never_emit_positive_prefilter(op):
    where_sql, _ = ClickHouseFilterBuilderV2(query_mode="span").translate(
        _trace_filter("input", op, "lighthouse-birch")
    )
    assert "positionCaseInsensitive(" not in where_sql
    assert "JSONType(input)" in where_sql


def test_environment_and_release_extract_otel_precedence():
    assert (
        extract_environment(
            {"deployment.environment": "prod"},
            {"deployment.environment": "staging"},
        )
        == "prod"
    )
    assert (
        extract_environment(
            {"langfuse.environment": "canary", "deployment.environment": "prod"},
            {},
        )
        == "canary"
    )
    assert (
        extract_environment(
            {},
            {"deployment.environment.name": "staging"},
        )
        == "staging"
    )
    assert extract_environment({}, {}) == "default"

    assert (
        extract_release(
            {"release": "r1", "service.version": "r2"},
            {},
        )
        == "r1"
    )
    assert (
        extract_release(
            {},
            {"service.version": "2.4.0"},
        )
        == "2.4.0"
    )
    assert (
        extract_release(
            {"langfuse.release": "lf-1", "release": "r1"},
            {},
        )
        == "lf-1"
    )
    assert extract_release({}, {}) == ""


