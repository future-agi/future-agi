"""Regression tests for Observe trace output, environment/release, and thumbs filters."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from tracer.services.clickhouse.query_builders.filters import (
    ClickHouseFilterBuilder,
    build_annotation_value_predicate,
    thumbs_vote_sql_expr,
)
from tracer.services.clickhouse.v2.adapter import (
    CH_INSERT_COLUMNS,
    adapt,
    extract_environment,
    extract_release,
    row_to_tuple,
)
from tracer.services.clickhouse.v2.query_builders.filters import (
    ClickHouseFilterBuilderV2,
)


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
    "builder_class", [ClickHouseFilterBuilder, ClickHouseFilterBuilderV2]
)
@pytest.mark.parametrize("col_id", ["input", "output"])
def test_input_output_filters_unwrap_json_strings_and_count_quoted_empty_as_empty(
    builder_class, col_id
):
    # A value stored as a JSON string ("lighthouse-birch") is compared unwrapped.
    unwrapped = (
        f"if(startsWith({col_id}, '\"') AND endsWith({col_id}, '\"') "
        f"AND JSONType({col_id}) = 'String', "
        f"JSONExtractString({col_id}), {col_id})"
    )
    where_sql, params = builder_class(query_mode="span").translate(
        _trace_filter(col_id, "equals", "lighthouse-birch")
    )
    assert unwrapped in where_sql
    assert "col_id}" not in where_sql
    assert "lighthouse-birch" in params.values()

    # An empty JSON string ("") counts as empty, as an empty string does.
    quoted_empty = "'\"\"'"
    sql_null, _ = builder_class(query_mode="span").translate(
        _trace_filter(col_id, "is_null", None)
    )
    assert f"{col_id} = ''" in sql_null
    assert f"{col_id} = {quoted_empty}" in sql_null

    sql_not_null, _ = builder_class(query_mode="span").translate(
        _trace_filter(col_id, "is_not_null", None)
    )
    assert f"{col_id} != ''" in sql_not_null
    assert f"{col_id} != {quoted_empty}" in sql_not_null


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


def test_adapter_populates_environment_and_release_columns():
    row = adapt(
        {
            "id": str(uuid4()),
            "trace_id": str(uuid4()),
            "project_id": str(uuid4()),
            "start_time": datetime.now(UTC),
            "name": "root",
            "span_attributes": {
                "deployment.environment": "prod",
                "service.version": "r1",
            },
            "resource_attributes": {},
        }
    )
    assert row.environment == "prod"
    assert row.release == "r1"
    mapped = dict(zip(CH_INSERT_COLUMNS, row_to_tuple(row), strict=True))
    assert mapped["environment"] == "prod"
    assert mapped["release"] == "r1"


def test_v2_environment_and_release_filters_read_columns_and_otel_fallbacks():
    env_builder = ClickHouseFilterBuilderV2(query_mode="trace")
    env_sql, env_params = env_builder.translate(
        _trace_filter("environment", "equals", "prod")
    )
    assert "deployment.environment" in env_sql
    assert "toString(environment)" in env_sql
    assert "prod" in env_params.values()

    rel_builder = ClickHouseFilterBuilderV2(query_mode="trace")
    rel_sql, rel_params = rel_builder.translate(
        _trace_filter("release", "equals", "r1")
    )
    assert "service.version" in rel_sql
    assert "toString(release)" in rel_sql
    assert "r1" in rel_params.values()


@pytest.mark.parametrize(
    "ui_value,expected_token",
    [
        ("thumbs_down", "down"),
        ("Thumbs Down", "down"),
        ("down", "down"),
        (False, "down"),
        ("thumbs_up", "up"),
        ("Thumbs Up", "up"),
        ("up", "up"),
        (True, "up"),
    ],
)
def test_thumbs_annotation_predicate_matches_wrapped_and_bare_api_scores(
    ui_value, expected_token
):
    params: dict[str, object] = {}

    def bind(prefix: str, val):
        key = f"{prefix}_{len(params)}"
        params[key] = val
        return key

    sql = build_annotation_value_predicate("thumbs", "equals", ui_value, bind=bind)
    expr = thumbs_vote_sql_expr("s.value")
    assert expr in sql
    # Handles both wrapped {"value": "down"} and bare "down" / false
    assert "JSONExtractString(s.value, 'value')" in sql
    assert "JSONExtractString(s.value)" in sql
    assert "JSONType(s.value) = 'Bool'" in sql
    assert (expected_token,) in params.values()


def test_clickhouse_filter_builder_thumbs_annotation_condition():
    label_id = str(uuid4())
    builder = ClickHouseFilterBuilder(query_mode="trace")
    where_sql, params = builder.translate(
        _trace_filter(
            label_id,
            "equals",
            "thumbs_down",
            col_type="ANNOTATION",
            ftype="thumbs",
        )
    )
    assert "JSONExtractString(s.value)" in where_sql
    assert ("down",) in params.values()
