"""Regression tests for Observe trace output, environment/release, and thumbs filters."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from tracer.services.clickhouse import oss_cdc_bootstrap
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
    ENVIRONMENT_FROM_ATTRS_SQL,
    ENVIRONMENT_READ_SQL,
    RELEASE_FROM_ATTRS_SQL,
    RELEASE_READ_SQL,
    ClickHouseFilterBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.span_list import (
    _ENVIRONMENT_RELEASE_COLUMNS,
    _PHYSICAL_SPAN_COLUMNS,
    SpanListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.trace_list import (
    TraceListQueryBuilderV2,
)
from tracer.services.public_query.builder import PublicObserveQueryBuilder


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


@pytest.mark.parametrize(
    "builder_class", [ClickHouseFilterBuilder, ClickHouseFilterBuilderV2]
)
@pytest.mark.parametrize("col_id", ["input", "output"])
@pytest.mark.parametrize("op", ["contains", "starts_with", "ends_with", "equals"])
def test_input_output_filters_prefilter_before_jsontype_for_safe_needles(
    builder_class, col_id, op
):
    where_sql, params = builder_class(query_mode="span").translate(
        _trace_filter(col_id, op, "lighthouse-birch")
    )
    prefilter_pos = where_sql.find(f"positionCaseInsensitive({col_id}, ")
    jsontype_pos = where_sql.find(f"JSONType({col_id})")
    assert prefilter_pos != -1
    assert jsontype_pos != -1
    assert prefilter_pos < jsontype_pos
    assert "lighthouse-birch" in params.values()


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


def test_v2_environment_and_release_filters_read_column_then_attributes():
    # The column when it holds a value, else the OTEL attributes: rows stored
    # with the 028 constants ('default' / '') still match after 039.
    env_builder = ClickHouseFilterBuilderV2(query_mode="trace")
    env_sql, env_params = env_builder.translate(
        _trace_filter("environment", "equals", "prod")
    )
    assert ENVIRONMENT_READ_SQL in env_sql
    assert "trimBoth(toString(environment)," in env_sql
    assert "NOT IN ('', 'default')" in env_sql
    assert "deployment.environment" in env_sql
    assert "prod" in env_params.values()

    rel_builder = ClickHouseFilterBuilderV2(query_mode="trace")
    rel_sql, rel_params = rel_builder.translate(
        _trace_filter("release", "equals", "r1")
    )
    assert RELEASE_READ_SQL in rel_sql
    assert "trimBoth(toString(release)," in rel_sql
    assert "!= ''" in rel_sql
    assert "service.version" in rel_sql
    assert "r1" in rel_params.values()


@pytest.mark.parametrize(
    ("column", "fallback"),
    [
        ("environment", ENVIRONMENT_FROM_ATTRS_SQL),
        ("release", RELEASE_FROM_ATTRS_SQL),
    ],
)
def test_read_fallback_computes_what_the_039_default_computes(column, fallback):
    # A row stored with the 028 constant must read as the value 039 computes
    # for a new row, preserving 039's key order and span-before-resource
    # precedence while trimming full ASCII whitespace and reading Date32 /
    # DateTime / DateTime64(9) resource subcolumns as text.
    assert r", ' \t\n\r\v\f')" in fallback
    assert ".:Date32)" in fallback
    assert ".:DateTime)" in fallback
    assert ".:`DateTime64(9)`)" in fallback
    assert not re.search(r"toString\(resource_attrs\.(?:`[^`]+`|\w+)\)", fallback)

    # Projecting away the extra whitespace trim argument and extra typed
    # date/datetime arms must match the 039 DEFAULT expression token-for-token.
    projected = fallback.replace(r", ' \t\n\r\v\f')", ")")
    extra_date_expr = (
        r"ifNull\(toString\(resource_attrs\.(?:`[^`]+`|\w+)\."
        r":(?:Date32|DateTime|`DateTime64\(9\)`)\), ''\)"
    )
    projected = re.sub(
        rf"{extra_date_expr} != '', {extra_date_expr}, ",
        "",
        projected,
    )
    as_default = re.sub(
        r"resource_attrs\.(`[^`]+`|\w+)\.:(String|Date)",
        lambda m: f"getSubcolumn(resource_attrs, '{m[1].strip('`')}.:`{m[2]}`')",
        projected,
    )
    assert "resource_attrs." not in as_default
    declared = oss_cdc_bootstrap._column(
        oss_cdc_bootstrap._tokens(oss_cdc_bootstrap._SPAN_COLUMNS[column])
    )
    assert declared[1] == "DEFAULT"
    assert declared[2] == oss_cdc_bootstrap._tokens(as_default)


@pytest.mark.parametrize("col_id", ["environment", "release"])
@pytest.mark.parametrize("trace_mode", [False, True])
def test_list_planner_plans_environment_and_release_with_the_read_expression(
    col_id, trace_mode
):
    # The bounded span, trace and session lists plan these leaves with the
    # filter builder's read expression: the column, else the OTEL attributes.
    expression = ENVIRONMENT_READ_SQL if col_id == "environment" else RELEASE_READ_SQL
    leaf = _trace_filter(col_id, "equals", "prod")
    if trace_mode:
        plans, residual = partition_trace_filter_plans(
            leaf, filter_builder_cls=ClickHouseFilterBuilderV2
        )
    else:
        plans, residual = partition_span_filter_plans(leaf)
    assert residual == []
    (plan,) = plans
    aggregate = " ".join(plan.aggregates)
    assert f"argMax({expression}, _peerdb_version)" in aggregate
    assert plan.seed_predicate == f"{expression} = %(latest_filter_param_0)s"
    assert plan.raw_witness_predicate == plan.seed_predicate
    # A bare-column index witness would miss rows holding the 028 constant.
    assert plan.raw_index_witness_predicate is None
    assert plan.source_metric == col_id
    assert plan.scope == ("any" if trace_mode else "span")
    assert "prod" in plan.params.values()


@pytest.mark.parametrize("trace_mode", [False, True])
def test_list_planner_sends_user_id_hash_to_the_end_user_residual(trace_mode):
    leaf = _trace_filter("user_id_hash", "equals", "hash-abc")
    if trace_mode:
        plans, residual = partition_trace_filter_plans(
            leaf, filter_builder_cls=ClickHouseFilterBuilderV2
        )
    else:
        plans, residual = partition_span_filter_plans(leaf)
    assert plans == []
    assert residual == leaf


@pytest.mark.parametrize("trace_mode", [False, True])
def test_list_planner_keeps_raw_user_id_hash_attribute_planned(trace_mode):
    leaf = _trace_filter(
        "user_id_hash", "equals", "hash-abc", col_type="SPAN_ATTRIBUTE"
    )
    if trace_mode:
        plans, residual = partition_trace_filter_plans(
            leaf, filter_builder_cls=ClickHouseFilterBuilderV2
        )
    else:
        plans, residual = partition_span_filter_plans(leaf)
    assert residual == []
    assert len(plans) == 1


@pytest.mark.parametrize("col_id", ["environment", "release"])
def test_legacy_trace_reader_keeps_the_legacy_plan_without_v2_columns(col_id):
    # A v1 trace reader runs against the legacy spans table, which has no
    # environment/release columns, so it keeps the legacy plan.
    leaf = _trace_filter(col_id, "equals", "prod")
    plans, residual = partition_trace_filter_plans(
        leaf, filter_builder_cls=ClickHouseFilterBuilder
    )
    assert residual == []
    (plan,) = plans
    assert "resource_attrs" not in " ".join(plan.aggregates)
    assert f"argMax({col_id}," not in " ".join(plan.aggregates)
    assert plan.source_metric != col_id


@pytest.mark.parametrize("col_id", ["environment", "release"])
def test_list_planner_null_ops_treat_unset_like_the_filter_builder(col_id):
    (null_plan,) = compile_span_filter_plans(_trace_filter(col_id, "is_null", None))
    if col_id == "environment":
        assert " = '' OR " in null_plan.predicate
        assert " = 'default'" in null_plan.predicate
    else:
        assert " = ''" in null_plan.predicate
        assert "'default'" not in null_plan.predicate

    (not_null_plan,) = compile_span_filter_plans(
        _trace_filter(col_id, "is_not_null", None)
    )
    if col_id == "environment":
        assert " != '' AND " in not_null_plan.predicate
        assert " != 'default'" in not_null_plan.predicate
    else:
        assert " != ''" in not_null_plan.predicate

    # A comparison keeps "default" as a value, as the filter builder does.
    (eq_plan,) = compile_span_filter_plans(_trace_filter(col_id, "equals", "default"))
    expression = ENVIRONMENT_READ_SQL if col_id == "environment" else RELEASE_READ_SQL
    assert eq_plan.seed_predicate == f"{expression} = %(latest_filter_param_0)s"
    assert eq_plan.params == {"latest_filter_param_0": "default"}


def test_list_planner_keeps_a_span_attribute_named_environment():
    leaf = _trace_filter(
        "environment", "equals", "prod", col_type="SPAN_ATTRIBUTE", ftype="text"
    )
    plans, residual = partition_span_filter_plans(leaf)
    assert residual == []
    assert len(plans) == 1


def test_span_list_collapse_packs_env_release_and_attribute_columns_for_filters():
    # Environment and release filters pack the columns and the attribute maps
    # the read expression falls back to into argMax(tuple(...), _version).
    consumer_sql = " AND ".join(
        ClickHouseFilterBuilderV2(query_mode="span").translate(
            _trace_filter(col_id, "equals", "prod")
        )[0]
        for col_id in ("environment", "release")
    )
    packed = set(SpanListQueryBuilderV2._latest_state_packed_columns(consumer_sql))

    assert packed <= set(_PHYSICAL_SPAN_COLUMNS)
    assert set(_ENVIRONMENT_RELEASE_COLUMNS) <= packed
    assert "attrs_string" in packed
    assert "resource_attrs" in packed


@pytest.mark.parametrize("group", ["environment", "release"])
def test_public_metrics_group_by_environment_and_release_uses_the_read_expression(
    group,
):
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

    expression = ENVIRONMENT_READ_SQL if group == "environment" else RELEASE_READ_SQL
    assert f"{expression} AS grp" in sql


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


@pytest.mark.parametrize("col_id", ["environment", "release"])
def test_environment_and_release_indexed_anchor_classification(col_id):
    # The read expression is not the raw indexed column, so no leaf anchors.
    for op, value, expected in [
        ("equals", "prod", False),
        ("in", ["prod", "staging"], False),
        ("not_equals", "prod", False),
        ("is_null", None, False),
        ("is_not_null", None, False),
    ]:
        (span_plan,) = compile_span_filter_plans(_trace_filter(col_id, op, value))
        assert SpanListQueryBuilderV2._plan_uses_indexed_anchor(span_plan) is expected

        trace_plans, residual = partition_trace_filter_plans(
            _trace_filter(col_id, op, value),
            filter_builder_cls=ClickHouseFilterBuilderV2,
        )
        assert residual == []
        assert (
            TraceListQueryBuilderV2._plan_uses_indexed_anchor(trace_plans[0])
            is expected
        )
