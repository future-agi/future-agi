"""Regression tests for Observe Prompt Name and Prompt Version system filters."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from uuid import UUID

import pytest

from tracer.selectors.eval_tasks.row_resolver import _validate_sample_ui_filters
from tracer.services.clickhouse.list_cursor import snapshot_cursor_supported
from tracer.services.clickhouse.query_builders.exact_graph_predicates import (
    compile_exact_graph_row_predicates,
)
from tracer.services.clickhouse.query_builders.filters import (
    PROMPT_NAME_ATTR_KEYS,
    PROMPT_VERSION_ATTR_KEYS,
    ClickHouseFilterBuilder,
)
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    compile_span_filter_plans,
    partition_span_filter_plans,
    partition_trace_filter_plans,
    targets_span_filter_domain,
    targets_trace_filter_domain,
)
from tracer.services.clickhouse.v2.query_builders.filters import (
    ClickHouseFilterBuilderV2,
    ExactGraphTraceFilterBuilderV2,
    rewrite_v1_sql_to_v2,
)
from tracer.services.clickhouse.v2.query_builders.span_list import (
    SpanListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.trace_list import (
    _replays_typed_attributes,
)

PROJECT_ID = str(UUID(int=101))
OTHER_PROJECT_ID = str(UUID(int=202))
BASE_TIME = datetime(2026, 12, 29, 12, 0, 0, tzinfo=UTC)
_PARAM_RE = re.compile(r"%\((?P<name>[A-Za-z0-9_]+)\)s")


def _prompt_filter(
    column_id: str,
    filter_op: str,
    filter_value: object,
    *,
    col_type: str | None = "SYSTEM_METRIC",
    filter_type: str = "text",
) -> list[dict[str, object]]:
    config: dict[str, object] = {
        "filter_type": filter_type,
        "filter_op": filter_op,
    }
    if col_type is not None:
        config["col_type"] = col_type
    if filter_op not in ("is_null", "is_not_null"):
        config["filter_value"] = filter_value
    item: dict[str, object] = {
        "column_id": column_id,
        "filter_config": config,
    }
    if col_type == "SYSTEM_METRIC":
        item["property_id"] = f"system_attribute:traces:{column_id}"
    return [item]


def _ch_literal(value: object) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, datetime):
        utc_dt = value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
        return f"'{utc_dt.strftime('%Y-%m-%d %H:%M:%S.%f')}'"
    if isinstance(value, tuple):
        inner = ", ".join(_ch_literal(member) for member in value)
        return f"({inner})"
    if isinstance(value, list):
        inner = ", ".join(_ch_literal(member) for member in value)
        return f"[{inner}]"
    escaped = str(value).replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def _render_chdb_sql(sql: str, params: dict[str, object]) -> str:
    return _PARAM_RE.sub(lambda match: _ch_literal(params[match.group("name")]), sql)


def _chdb_query_rows(
    session: object, sql: str, params: dict[str, object]
) -> list[dict[str, object]]:
    rendered = _render_chdb_sql(sql, params)
    raw = session.query(rendered, "JSONEachRow").bytes().decode("utf-8").strip()  # type: ignore[attr-defined]
    if not raw:
        return []
    return [json.loads(line) for line in raw.splitlines() if line.strip()]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("column_id", "expected_keys", "expects_number_fallback"),
    [
        ("prompt_name", PROMPT_NAME_ATTR_KEYS, False),
        ("prompt_version", PROMPT_VERSION_ATTR_KEYS, True),
    ],
)
@pytest.mark.parametrize("col_type", ["SYSTEM_METRIC", "NORMAL", None])
def test_v2_filter_builder_maps_prompt_system_filters_to_otlp_attributes(
    column_id: str,
    expected_keys: tuple[str, ...],
    expects_number_fallback: bool,
    col_type: str | None,
):
    builder = ClickHouseFilterBuilderV2(query_mode="trace")
    sql, params = builder.translate(
        _prompt_filter(column_id, "in", ["v1"], col_type=col_type)
    )

    for key in expected_keys:
        assert f"attrs_string['{key}']" in sql
    if expects_number_fallback:
        assert "attrs_number['gen_ai.prompt.template.version']" in sql
    else:
        assert "attrs_number" not in sql
    assert "isNotNull(" in sql
    assert ("v1",) in params.values()


@pytest.mark.unit
@pytest.mark.parametrize("column_id", ["prompt_name", "prompt_version"])
def test_v1_filter_builder_uses_legacy_span_attr_maps_for_prompt_filters(
    column_id: str,
):
    builder = ClickHouseFilterBuilder(query_mode="span")
    sql, params = builder.translate(
        _prompt_filter(column_id, "contains", "Answer with context")
    )

    expected_otlp_key = (
        "gen_ai.prompt.template.name"
        if column_id == "prompt_name"
        else "gen_ai.prompt.template.version"
    )
    assert f"span_attr_str['{expected_otlp_key}']" in sql
    assert "attrs_string" not in sql
    assert "Answer with context" in params.values()


@pytest.mark.unit
@pytest.mark.parametrize("column_id", ["prompt_name", "prompt_version"])
def test_explicit_span_attribute_keeps_literal_key_without_alias_expansion(
    column_id: str,
):
    builder = ClickHouseFilterBuilderV2(query_mode="span")
    sql, params = builder.translate(
        _prompt_filter(column_id, "equals", "custom-val", col_type="SPAN_ATTRIBUTE")
    )

    assert "gen_ai.prompt.template." not in sql
    assert column_id in params.values()
    assert "custom-val" in params.values()

    plans, residual = partition_trace_filter_plans(
        _prompt_filter(column_id, "equals", "custom-val", col_type="SPAN_ATTRIBUTE"),
        filter_builder_cls=ClickHouseFilterBuilderV2,
    )
    assert residual == []
    assert len(plans) == 1
    assert "gen_ai.prompt.template." not in " ".join(plans[0].aggregates)


@pytest.mark.unit
@pytest.mark.parametrize("column_id", ["prompt_name", "prompt_version"])
def test_prompt_filter_binds_hostile_values_as_parameters(column_id: str):
    hostile_value = "v1'; DROP TABLE spans; --"
    builder = ClickHouseFilterBuilderV2(query_mode="trace")
    sql, params = builder.translate(
        _prompt_filter(column_id, "equals", hostile_value)
    )

    assert hostile_value not in sql
    assert hostile_value.lower() in params.values()

    plans, residual = partition_trace_filter_plans(
        _prompt_filter(column_id, "equals", hostile_value),
        filter_builder_cls=ClickHouseFilterBuilderV2,
    )
    assert residual == []
    assert len(plans) == 1
    assert hostile_value not in plans[0].predicate
    assert hostile_value.lower() in plans[0].params.values()


@pytest.mark.unit
@pytest.mark.parametrize("column_id", ["prompt_name", "prompt_version"])
def test_trace_mode_is_null_uses_grouped_absence_in_builder_and_exact_graph(
    column_id: str,
):
    for builder_cls in (ClickHouseFilterBuilderV2, ExactGraphTraceFilterBuilderV2):
        null_sql, _ = builder_cls(query_mode="trace").translate(
            _prompt_filter(column_id, "is_null", None)
        )
        assert "trace_id NOT IN (" in null_sql
        assert "IS NOT NULL" in null_sql

        not_null_sql, _ = builder_cls(query_mode="trace").translate(
            _prompt_filter(column_id, "is_not_null", None)
        )
        assert "trace_id IN (" in not_null_sql
        assert "IS NOT NULL" in not_null_sql


@pytest.mark.unit
@pytest.mark.parametrize("column_id", ["prompt_name", "prompt_version"])
@pytest.mark.parametrize("trace_mode", [False, True])
def test_latest_filter_planner_plans_prompt_filters_and_cursor_support(
    column_id: str, trace_mode: bool
):
    leaf = _prompt_filter(column_id, "in", ["v1"])
    if trace_mode:
        plans, residual = partition_trace_filter_plans(
            leaf, filter_builder_cls=ClickHouseFilterBuilderV2
        )
        assert targets_trace_filter_domain(
            _prompt_filter(column_id, "equals", "v1", col_type="NORMAL")
        )
        assert snapshot_cursor_supported(leaf, resource="observe_traces")
    else:
        plans, residual = partition_span_filter_plans(leaf)
        assert targets_span_filter_domain(
            _prompt_filter(column_id, "equals", "v1", col_type="NORMAL")
        )
        assert snapshot_cursor_supported(leaf, resource="observe_spans")

    assert residual == []
    (plan,) = plans
    aggregate_sql = " ".join(plan.aggregates)
    expected_expr = ClickHouseFilterBuilder.PROMPT_SYSTEM_METRIC_EXPRS[column_id]
    assert f"argMax(tuple({expected_expr}), _peerdb_version).1" in aggregate_sql
    assert "isNotNull(" in plan.predicate
    assert plan.source_metric == column_id
    assert plan.scope == ("any" if trace_mode else "span")
    assert plan.raw_witness_predicate == plan.seed_predicate
    assert plan.raw_witness_rank == 0
    assert _replays_typed_attributes(plan)

    # Trace mode and grouped-null span mode (session graphs) exclude any group
    # where a live span carries a prompt attribute.
    if trace_mode:
        null_plans, null_residual = partition_trace_filter_plans(
            _prompt_filter(column_id, "is_null", None),
            filter_builder_cls=ClickHouseFilterBuilderV2,
        )
        assert null_residual == []
        (null_plan,) = null_plans
        assert null_plan.exclude_group_matches is True
        assert null_plan.predicate.startswith("isNotNull(")
        assert null_plan.seed_predicate.startswith("NOT isNotNull(")
        assert "countIf(isNotNull(" in null_plan.grouped_match_predicate()
        assert null_plan.grouped_match_predicate().endswith("= 0")
    else:
        (plain_null_plan,) = compile_span_filter_plans(
            _prompt_filter(column_id, "is_null", None),
            group_attribute_nulls=False,
        )
        assert plain_null_plan.exclude_group_matches is False
        assert plain_null_plan.predicate.startswith("NOT isNotNull(")

        (grouped_null_plan,) = compile_span_filter_plans(
            _prompt_filter(column_id, "is_null", None),
            group_attribute_nulls=True,
        )
        assert grouped_null_plan.exclude_group_matches is True
        assert grouped_null_plan.predicate.startswith("isNotNull(")
        assert grouped_null_plan.seed_predicate.startswith("NOT isNotNull(")


@pytest.mark.unit
@pytest.mark.parametrize("column_id", ["prompt_name", "prompt_version"])
@pytest.mark.parametrize(
    ("filter_op", "filter_value"),
    [
        ("equals", "v1"),
        ("not_equals", "v1"),
        ("in", ["v1", "v2"]),
        ("not_in", ["v1"]),
        ("contains", "Answer"),
        ("not_contains", "Answer"),
        ("starts_with", "Ans"),
        ("ends_with", "v1"),
        ("is_null", None),
        ("is_not_null", None),
    ],
)
def test_exact_graph_row_predicates_compile_prompt_filters_without_subqueries(
    column_id: str, filter_op: str, filter_value: object
):
    plan = compile_exact_graph_row_predicates(
        _prompt_filter(column_id, filter_op, filter_value),
        project_id=PROJECT_ID,
        observe_type="trace",
    )
    assert len(plan.predicates) == 1
    assert "SELECT" not in plan.predicates[0].upper()
    assert "gen_ai.prompt.template." in plan.predicates[0]


@pytest.mark.unit
def test_span_list_latest_state_packs_attribute_maps_for_prompt_filters():
    name_sql, _ = ClickHouseFilterBuilderV2(query_mode="span").translate(
        _prompt_filter("prompt_name", "contains", "Answer")
    )
    name_packed = set(SpanListQueryBuilderV2._latest_state_packed_columns(name_sql))
    assert "attrs_string" in name_packed

    version_sql, _ = ClickHouseFilterBuilderV2(query_mode="span").translate(
        _prompt_filter("prompt_version", "equals", "v1")
    )
    version_packed = set(
        SpanListQueryBuilderV2._latest_state_packed_columns(version_sql)
    )
    assert "attrs_string" in version_packed
    assert "attrs_number" in version_packed


@pytest.mark.unit
def test_eval_task_ui_filter_validation_accepts_prompt_system_filters():
    _validate_sample_ui_filters(
        [
            *_prompt_filter("prompt_name", "contains", "Answer", col_type="NORMAL"),
            *_prompt_filter("prompt_version", "in", ["v1"], col_type="SYSTEM_METRIC"),
        ]
    )


@pytest.mark.unit
def test_chdb_prompt_filters_match_otlp_openinference_numeric_and_legacy_spans():
    chdb = pytest.importorskip("chdb")
    session = chdb.session.Session()
    session.query(
        "CREATE TABLE spans ("
        "project_id String, "
        "trace_id String, "
        "id String, "
        "parent_span_id String DEFAULT '', "
        "start_time DateTime64(6, 'UTC'), "
        "is_deleted UInt8 DEFAULT 0, "
        "_version UInt64 DEFAULT 1, "
        "attrs_string Map(String, String) DEFAULT map(), "
        "attrs_number Map(String, Float64) DEFAULT map()"
        ") ENGINE = Memory"
    )

    def insert_span(
        trace_id: str,
        span_id: str,
        *,
        project_id: str = PROJECT_ID,
        parent_span_id: str = "",
        attrs_string: dict[str, str] | None = None,
        attrs_number: dict[str, float] | None = None,
        is_deleted: int = 0,
        version: int = 1,
    ) -> None:
        str_pairs = ", ".join(
            f"{_ch_literal(key)}, {_ch_literal(val)}"
            for key, val in (attrs_string or {}).items()
        )
        num_pairs = ", ".join(
            f"{_ch_literal(key)}, {_ch_literal(val)}"
            for key, val in (attrs_number or {}).items()
        )
        session.query(
            "INSERT INTO spans VALUES ("
            f"{_ch_literal(project_id)}, {_ch_literal(trace_id)}, "
            f"{_ch_literal(span_id)}, {_ch_literal(parent_span_id)}, "
            f"{_ch_literal(BASE_TIME)}, {is_deleted}, {version}, "
            f"map({str_pairs}), map({num_pairs}))"
        )

    # Multi-span OTLP traces reproducing qa-1229-custom-otel (root AGENT without
    # prompt attrs + child LLM with gen_ai.prompt.template.{name,version}).
    insert_span("t-otlp-v1-a", "s-a-root")
    insert_span(
        "t-otlp-v1-a",
        "s-a-llm",
        parent_span_id="s-a-root",
        attrs_string={
            "gen_ai.prompt.template.name": "Answer with context: {q}",
            "gen_ai.prompt.template.version": "v1",
        },
    )
    insert_span("t-otlp-v1-b", "s-b-root")
    insert_span(
        "t-otlp-v1-b",
        "s-b-llm",
        parent_span_id="s-b-root",
        attrs_string={
            "gen_ai.prompt.template.name": "Answer with context: {q}",
            "gen_ai.prompt.template.version": "v1",
        },
    )
    insert_span("t-otlp-v2", "s-c-root")
    insert_span(
        "t-otlp-v2",
        "s-c-llm",
        parent_span_id="s-c-root",
        attrs_string={
            "gen_ai.prompt.template.name": "Answer concisely with citations: {q}",
            "gen_ai.prompt.template.version": "v2",
        },
    )
    # OTel gen_ai.prompt.name + OpenInference llm.prompt_template.version.
    insert_span(
        "t-openinference",
        "s-oi-root",
        attrs_string={
            "gen_ai.prompt.name": "Support Triage",
            "llm.prompt_template.version": "v3",
        },
    )
    # Numeric prompt version (Langfuse integer version stored in attrs_number).
    insert_span(
        "t-numeric-ver",
        "s-num-root",
        attrs_string={"gen_ai.prompt.template.name": "Capital QA"},
        attrs_number={"gen_ai.prompt.template.version": 4.0},
    )
    # Legacy prompt_name / prompt_version attrs (matrix seeder compatibility).
    insert_span(
        "t-legacy",
        "s-leg-root",
        attrs_string={"prompt_name": "legacy_prompt", "prompt_version": "pv0"},
    )
    # Empty primary key falls through to secondary alias key.
    insert_span(
        "t-fallthrough",
        "s-ft-root",
        attrs_string={
            "gen_ai.prompt.template.name": "",
            "gen_ai.prompt.name": "Fallback Prompt",
            "gen_ai.prompt.template.version": "",
            "prompt.version": "v-fallback",
        },
    )
    # Trace with NO prompt attributes on any span.
    insert_span("t-no-prompt", "s-np-root")
    insert_span("t-no-prompt", "s-np-child", parent_span_id="s-np-root")
    # Other-tenant span reusing trace_id must never leak into PROJECT_ID reads.
    insert_span(
        "t-no-prompt",
        "s-other-tenant",
        project_id=OTHER_PROJECT_ID,
        attrs_string={
            "gen_ai.prompt.template.name": "Answer with context: {q}",
            "gen_ai.prompt.template.version": "v1",
        },
    )

    def run_builder_trace_filter(
        column_id: str, filter_op: str, filter_value: object
    ) -> set[str]:
        builder = ClickHouseFilterBuilderV2(
            table="spans", project_id=PROJECT_ID, query_mode="trace"
        )
        where_sql, params = builder.translate(
            _prompt_filter(column_id, filter_op, filter_value)
        )
        rows = _chdb_query_rows(
            session,
            f"SELECT DISTINCT trace_id FROM spans "
            f"WHERE project_id = %(project_id)s AND is_deleted = 0 AND ({where_sql})",
            {**params, "project_id": PROJECT_ID},
        )
        return {str(row["trace_id"]) for row in rows}

    def run_builder_span_filter(
        column_id: str, filter_op: str, filter_value: object
    ) -> set[str]:
        builder = ClickHouseFilterBuilderV2(
            table="spans", project_id=PROJECT_ID, query_mode="span"
        )
        where_sql, params = builder.translate(
            _prompt_filter(column_id, filter_op, filter_value)
        )
        rows = _chdb_query_rows(
            session,
            f"SELECT id FROM spans "
            f"WHERE project_id = %(project_id)s AND is_deleted = 0 AND ({where_sql})",
            {**params, "project_id": PROJECT_ID},
        )
        return {str(row["id"]) for row in rows}

    def run_latest_plan_trace_filter(
        column_id: str, filter_op: str, filter_value: object
    ) -> set[str]:
        plans, residual = partition_trace_filter_plans(
            _prompt_filter(column_id, filter_op, filter_value),
            filter_builder_cls=ClickHouseFilterBuilderV2,
        )
        assert residual == []
        (plan,) = plans
        aggregates = ", ".join(
            rewrite_v1_sql_to_v2(aggregate) for aggregate in plan.aggregates
        )
        having = rewrite_v1_sql_to_v2(plan.grouped_match_predicate())
        sql = (
            "SELECT trace_id FROM ("
            "SELECT project_id, trace_id, id, start_time, "
            "argMax(is_deleted, _version) AS latest_is_deleted, "
            f"{aggregates} "
            "FROM spans WHERE project_id = %(project_id)s "
            "GROUP BY project_id, trace_id, id, start_time"
            ") WHERE latest_is_deleted = 0 "
            f"GROUP BY trace_id HAVING {having}"
        )
        rows = _chdb_query_rows(
            session, sql, {**plan.params, "project_id": PROJECT_ID}
        )
        return {str(row["trace_id"]) for row in rows}

    all_with_prompt_version = {
        "t-otlp-v1-a",
        "t-otlp-v1-b",
        "t-otlp-v2",
        "t-openinference",
        "t-numeric-ver",
        "t-legacy",
        "t-fallthrough",
    }
    cases = [
        ("prompt_version", "in", ["v1"], {"t-otlp-v1-a", "t-otlp-v1-b"}),
        ("prompt_version", "equals", "V1", {"t-otlp-v1-a", "t-otlp-v1-b"}),
        ("prompt_version", "equals", "v2", {"t-otlp-v2"}),
        ("prompt_version", "equals", "v3", {"t-openinference"}),
        ("prompt_version", "equals", "4", {"t-numeric-ver"}),
        ("prompt_version", "equals", "pv0", {"t-legacy"}),
        ("prompt_version", "equals", "v-fallback", {"t-fallthrough"}),
        (
            "prompt_version",
            "not_in",
            ["v1"],
            all_with_prompt_version - {"t-otlp-v1-a", "t-otlp-v1-b"},
        ),
        (
            "prompt_version",
            "not_equals",
            "v1",
            all_with_prompt_version - {"t-otlp-v1-a", "t-otlp-v1-b"},
        ),
        ("prompt_version", "is_not_null", None, all_with_prompt_version),
        ("prompt_version", "is_null", None, {"t-no-prompt"}),
        (
            "prompt_name",
            "contains",
            "Answer with context",
            {"t-otlp-v1-a", "t-otlp-v1-b"},
        ),
        ("prompt_name", "starts_with", "support", {"t-openinference"}),
        ("prompt_name", "ends_with", "prompt", {"t-legacy", "t-fallthrough"}),
        (
            "prompt_name",
            "not_contains",
            "Answer",
            {"t-openinference", "t-numeric-ver", "t-legacy", "t-fallthrough"},
        ),
        ("prompt_name", "is_null", None, {"t-no-prompt"}),
    ]
    for column_id, filter_op, filter_value, expected in cases:
        assert run_builder_trace_filter(column_id, filter_op, filter_value) == expected
        assert (
            run_latest_plan_trace_filter(column_id, filter_op, filter_value) == expected
        )

    assert run_builder_span_filter("prompt_version", "in", ["v1"]) == {
        "s-a-llm",
        "s-b-llm",
    }
    assert run_builder_span_filter("prompt_version", "not_in", ["v1"]) == {
        "s-c-llm",
        "s-oi-root",
        "s-num-root",
        "s-leg-root",
        "s-ft-root",
    }
    assert run_builder_span_filter("prompt_version", "is_null", None) == {
        "s-a-root",
        "s-b-root",
        "s-c-root",
        "s-np-root",
        "s-np-child",
    }
    assert run_builder_span_filter(
        "prompt_name", "contains", "Answer with context"
    ) == {
        "s-a-llm",
        "s-b-llm",
    }

    # Latest-version replay: clearing or soft-deleting a span's prompt attr
    # removes it from positive matches and admits its trace to is_null.
    insert_span(
        "t-cleared",
        "s-clr-root",
        attrs_string={"gen_ai.prompt.template.version": "v1"},
        version=1,
    )
    insert_span("t-cleared", "s-clr-root", attrs_string={}, version=2)
    insert_span("t-deleted-child", "s-del-root", version=1)
    insert_span(
        "t-deleted-child",
        "s-del-llm",
        parent_span_id="s-del-root",
        attrs_string={"gen_ai.prompt.template.version": "v1"},
        version=1,
    )
    insert_span(
        "t-deleted-child",
        "s-del-llm",
        parent_span_id="s-del-root",
        attrs_string={"gen_ai.prompt.template.version": "v1"},
        is_deleted=1,
        version=2,
    )

    assert run_latest_plan_trace_filter("prompt_version", "equals", "v1") == {
        "t-otlp-v1-a",
        "t-otlp-v1-b",
    }
    assert run_latest_plan_trace_filter("prompt_version", "is_null", None) == {
        "t-no-prompt",
        "t-cleared",
        "t-deleted-child",
    }
    assert run_builder_trace_filter("prompt_version", "is_null", None) == {
        "t-no-prompt",
        "t-cleared",
        "t-deleted-child",
    }
