"""Regression tests for Observe trace output, environment/release, and thumbs filters."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from tracer.services.clickhouse.query_builders.filters import (
    ClickHouseFilterBuilder,
    build_annotation_value_predicate,
    thumbs_vote_sql_expr,
)
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    compile_span_filter_plans,
    partition_span_filter_plans,
    partition_trace_filter_plans,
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
from tracer.services.clickhouse.v2.query_builders.span_list import (
    _ENVIRONMENT_RELEASE_COLUMNS,
    _PHYSICAL_SPAN_COLUMNS,
    SpanListQueryBuilderV2,
)
from tracer.services.public_query.builder import PublicObserveQueryBuilder

# A bare environment or release column: not a quoted attribute key such as
# 'environment' and not a path segment such as 'deployment.environment'.
_BARE_ENVIRONMENT_OR_RELEASE = re.compile(
    r"(?<![\w.'`])(environment|release)(?![\w.'`])"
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


def test_spans_inserts_name_only_columns_every_spans_table_has():
    # A fresh install's spans table has no environment or release column, so
    # span inserts do not name them; the OTEL attributes stay in the row.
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
    assert "environment" not in CH_INSERT_COLUMNS
    assert "release" not in CH_INSERT_COLUMNS
    mapped = dict(zip(CH_INSERT_COLUMNS, row_to_tuple(row), strict=True))
    assert "deployment.environment" in mapped["attrs_string"]
    assert "service.version" in mapped["attrs_string"]


def test_v2_environment_and_release_filters_read_otel_attributes():
    env_builder = ClickHouseFilterBuilderV2(query_mode="trace")
    env_sql, env_params = env_builder.translate(
        _trace_filter("environment", "equals", "prod")
    )
    assert "attrs_string['deployment.environment']" in env_sql
    assert "resource_attrs.`deployment.environment`" in env_sql
    # Every key the writers read, on the span and on the resource, trimmed.
    assert "resource_attrs.`environment`" in env_sql
    assert "trimBoth(attrs_string['langfuse.environment'])" in env_sql
    assert "toString(environment)" not in env_sql
    assert "environment != ''" not in env_sql
    assert "prod" in env_params.values()

    rel_builder = ClickHouseFilterBuilderV2(query_mode="trace")
    rel_sql, rel_params = rel_builder.translate(
        _trace_filter("release", "equals", "r1")
    )
    assert "attrs_string['service.version']" in rel_sql
    assert "resource_attrs.`service.version`" in rel_sql
    assert "toString(resource_attrs.`service.version`.:Date)" in rel_sql
    assert "toString(release)" not in rel_sql
    assert "release != ''" not in rel_sql
    assert "r1" in rel_params.values()


@pytest.mark.parametrize("col_id", ["environment", "release"])
@pytest.mark.parametrize("trace_mode", [False, True])
def test_list_planner_plans_environment_and_release_from_otel_attributes(
    col_id, trace_mode
):
    # The bounded span, trace and session lists plan these leaves in the
    # latest-state election, which reads the raw attribute columns, using the
    # filter builder's OTEL expression rather than one attribute key.
    leaf = _trace_filter(col_id, "equals", "prod")
    if trace_mode:
        plans, residual = partition_trace_filter_plans(
            leaf, filter_builder_cls=ClickHouseFilterBuilderV2
        )
    else:
        plans, residual = partition_span_filter_plans(leaf)
    assert residual == []
    (plan,) = plans
    expected_expr = (
        ClickHouseFilterBuilderV2._environment_expr()
        if col_id == "environment"
        else ClickHouseFilterBuilderV2._release_expr()
    )
    aggregate = " ".join(plan.aggregates)
    assert expected_expr in aggregate
    assert "resource_attrs" in aggregate
    assert f"attrs_string['{col_id}']" in aggregate
    assert plan.source_metric == col_id
    assert plan.scope == ("any" if trace_mode else "span")
    assert "prod" in plan.params.values()


@pytest.mark.parametrize("col_id", ["environment", "release"])
def test_legacy_trace_reader_keeps_the_legacy_plan_without_v2_columns(col_id):
    # A v1 trace reader runs against the legacy spans table, which has no
    # resource_attrs column, so it keeps the legacy plan.
    leaf = _trace_filter(col_id, "equals", "prod")
    plans, residual = partition_trace_filter_plans(
        leaf, filter_builder_cls=ClickHouseFilterBuilder
    )
    assert residual == []
    (plan,) = plans
    assert "resource_attrs" not in " ".join(plan.aggregates)
    assert plan.source_metric != col_id


@pytest.mark.parametrize("col_id", ["environment", "release"])
def test_list_planner_null_ops_treat_unset_like_the_filter_builder(col_id):
    unset = "('', 'default')" if col_id == "environment" else "('')"
    for op in ("is_null", "is_not_null"):
        (plan,) = compile_span_filter_plans(_trace_filter(col_id, op, None))
        assert f"IN {unset}, NULL" in " ".join(plan.aggregates)
    # A comparison keeps "default" as a value, as the filter builder does.
    (plan,) = compile_span_filter_plans(_trace_filter(col_id, "equals", "default"))
    assert ", NULL," not in " ".join(plan.aggregates)


def test_list_planner_keeps_a_span_attribute_named_environment():
    leaf = _trace_filter(
        "environment", "equals", "prod", col_type="SPAN_ATTRIBUTE", ftype="text"
    )
    plans, residual = partition_span_filter_plans(leaf)
    assert residual == []
    assert len(plans) == 1


def test_span_list_collapse_packs_no_028_column_for_env_release_filters():
    # A fresh install's spans table has the 002 columns and not the 028 ones;
    # the filters' attribute keys must not pull either 028 column into the
    # latest-state collapse.
    consumer_sql = " AND ".join(
        ClickHouseFilterBuilderV2(query_mode="span").translate(
            _trace_filter(col_id, "equals", "prod")
        )[0]
        for col_id in ("environment", "release")
    )
    packed = set(SpanListQueryBuilderV2._latest_state_packed_columns(consumer_sql))

    assert packed <= set(_PHYSICAL_SPAN_COLUMNS)
    assert not packed & set(_ENVIRONMENT_RELEASE_COLUMNS)
    assert {"attrs_string", "resource_attrs"} <= packed


@pytest.mark.parametrize("group", ["environment", "release"])
def test_public_metrics_group_by_environment_and_release_reads_otel_attributes(group):
    builder = PublicObserveQueryBuilder(project_id=str(uuid4()), filters=[])
    sql, _ = builder.build_public_metrics(
        start=datetime(2026, 12, 1, tzinfo=UTC),
        end=datetime(2026, 12, 2, tzinfo=UTC),
        interval="day",
        group=group,
        group_key=None,
        metrics=["trace_count"],
        groups_limit=11,
    )

    # Neither 028 column is read or packed, so a fresh install can answer it.
    assert not _BARE_ENVIRONMENT_OR_RELEASE.search(sql)
    assert "attrs_string" in sql
    assert "resource_attrs" in sql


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
