"""ClickHouse SQL execution tests for session and user analytics usage deduplication."""

from __future__ import annotations

import json
import re
from types import SimpleNamespace

import pytest
from clickhouse_driver.util.escape import escape_params

from tracer.services.clickhouse.v2.query_builders.session_analytics import (
    SessionAnalyticsQueryBuilderV2,
)

pytestmark = pytest.mark.unit

PROJECT_ID = "11111111-1111-1111-1111-111111111111"
SESSION_A = "22222222-2222-2222-2222-222222222222"
SESSION_B = "22222222-2222-2222-2222-222222222223"
SESSION_OLD = "22222222-2222-2222-2222-222222222229"
USER_A = "33333333-3333-3333-3333-333333333333"
USER_OLD = "33333333-3333-3333-3333-333333333339"
USER_EMPTY = "33333333-3333-3333-3333-333333333399"
NIL_UUID = "00000000-0000-0000-0000-000000000000"


def _span_row(
    *,
    trace_id: str,
    span_id: str,
    parent_span_id: str = "",
    name: str = "chat",
    observation_type: str = "llm",
    start_time: str = "2026-07-01 10:00:00.000000",
    end_time: str | None = "2026-07-01 10:00:01.000000",
    trace_session_id: str | None = SESSION_A,
    end_user_id: str | None = USER_A,
    cost: float = 0.0,
    total_tokens: int = 0,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    input_text: str = "",
    attrs_string: dict[str, str] | None = None,
    version: int = 1,
    is_deleted: int = 0,
) -> tuple:
    attrs = attrs_string or {}
    return (
        PROJECT_ID,
        observation_type,
        "svc",
        start_time,
        end_time,
        trace_id,
        span_id,
        parent_span_id,
        name,
        trace_session_id,
        end_user_id,
        float(cost),
        int(total_tokens),
        int(prompt_tokens),
        int(completion_tokens),
        input_text,
        list(attrs.keys()),
        list(attrs.values()),
        int(version),
        int(is_deleted),
    )


def _execute_chdb(
    chdb,
    sql: str,
    params: dict,
    rows: list[tuple],
    *,
    session_remaps: list[tuple[str, str]] | None = None,
    user_remaps: list[tuple[str, str]] | None = None,
) -> list[dict]:
    context = SimpleNamespace(server_info=SimpleNamespace(get_timezone=lambda: "UTC"))
    rendered = sql % escape_params(params, context)
    rendered = re.sub(
        r"((?:trace_session_id_remap|end_user_id_remap)(?:\s+AS\s+\w+)?)\s+FINAL\b",
        r"\1",
        rendered,
    )
    rendered = re.sub(r"\bPREWHERE\b", "WHERE", rendered)

    columns = (
        "project_id UUID, observation_type LowCardinality(String), service_name String, "
        "start_time DateTime64(6, 'UTC'), end_time Nullable(DateTime64(6, 'UTC')), "
        "trace_id String, id String, parent_span_id String, name String, "
        "trace_session_id Nullable(UUID), end_user_id Nullable(UUID), "
        "cost Float64, total_tokens Int32, prompt_tokens Int32, completion_tokens Int32, "
        "input String, attrs_keys Array(String), attrs_vals Array(String), "
        "_version UInt64, is_deleted UInt8"
    )

    def _map_sql(entries: list[tuple[str, str]] | None) -> str:
        if not entries:
            return (
                "SELECT toUUID('00000000-0000-0000-0000-000000000000') AS old_id, toUUID('00000000-0000-0000-0000-000000000000') AS new_id "
                "WHERE 0"
            )
        lit = escape_params({"rows": tuple(entries)}, context)["rows"][1:-1]
        return f"SELECT * FROM values('old_id UUID, new_id UUID', {lit})"

    row_literals = escape_params({"rows": tuple(rows), "columns": columns}, context)
    spans_cte = (
        "SELECT project_id, observation_type, service_name, start_time, end_time, "
        "trace_id, id, parent_span_id, name, trace_session_id, end_user_id, "
        "cost, total_tokens, prompt_tokens, completion_tokens, input, "
        "CAST(mapFromArrays(attrs_keys, attrs_vals), 'Map(LowCardinality(String), String)') "
        "AS attrs_string, _version, is_deleted "
        f"FROM values({row_literals['columns']}, {row_literals['rows'][1:-1]})"
    )
    ts_cte = _map_sql(session_remaps)
    eu_cte = _map_sql(user_remaps)

    body = rendered.lstrip()
    assert body.startswith("WITH"), body
    full_sql = (
        f"WITH spans AS ({spans_cte}), "
        f"trace_session_id_remap AS ({ts_cte}), "
        f"end_user_id_remap AS ({eu_cte}), "
        f"{body[4:]}"
    )
    raw = str(chdb.query(full_sql, "JSONEachRow")).strip()
    if not raw:
        return []
    return [json.loads(line) for line in raw.splitlines() if line.strip()]


def test_invoke_agent_and_pydantic_summaries_counted_once_across_all_three_queries():
    chdb = pytest.importorskip("chdb")
    rows = [
        # Trace 1: invoke_agent parent + intervening chain + 2 chat LLM children
        _span_row(
            trace_id="t-genai",
            span_id="agent-1",
            parent_span_id="",
            name="invoke_agent",
            observation_type="agent",
            start_time="2026-07-01 10:00:00.000000",
            end_time="2026-07-01 10:00:05.000000",
            cost=0.00056,
            total_tokens=160,
            prompt_tokens=100,
            completion_tokens=60,
            input_text="hello-agent",
            attrs_string={"gen_ai.operation.name": "invoke_agent"},
        ),
        _span_row(
            trace_id="t-genai",
            span_id="loop-1",
            parent_span_id="agent-1",
            name="event_loop",
            observation_type="chain",
            start_time="2026-07-01 10:00:01.000000",
            end_time="2026-07-01 10:00:04.000000",
        ),
        _span_row(
            trace_id="t-genai",
            span_id="chat-1",
            parent_span_id="loop-1",
            name="chat",
            observation_type="llm",
            start_time="2026-07-01 10:00:01.500000",
            end_time="2026-07-01 10:00:02.500000",
            cost=0.00028,
            total_tokens=80,
            prompt_tokens=50,
            completion_tokens=30,
        ),
        _span_row(
            trace_id="t-genai",
            span_id="chat-2",
            parent_span_id="loop-1",
            name="chat",
            observation_type="llm",
            start_time="2026-07-01 10:00:03.000000",
            end_time="2026-07-01 10:00:04.000000",
            cost=0.00028,
            total_tokens=80,
            prompt_tokens=50,
            completion_tokens=30,
        ),
        # Trace 2: pydantic_ai.agent.run parent + 1 immediate LLM child
        _span_row(
            trace_id="t-pydantic",
            span_id="pyd-1",
            parent_span_id="",
            name="pydantic_ai.agent.run",
            observation_type="chain",
            start_time="2026-07-01 10:05:00.000000",
            end_time="2026-07-01 10:05:02.000000",
            cost=0.001,
            total_tokens=100,
            prompt_tokens=70,
            completion_tokens=30,
            input_text="hello-pydantic",
        ),
        _span_row(
            trace_id="t-pydantic",
            span_id="pyd-llm",
            parent_span_id="pyd-1",
            name="chat",
            observation_type="llm",
            start_time="2026-07-01 10:05:00.500000",
            end_time="2026-07-01 10:05:01.500000",
            cost=0.001,
            total_tokens=100,
            prompt_tokens=70,
            completion_tokens=30,
        ),
    ]

    builder = SessionAnalyticsQueryBuilderV2(project_id=PROJECT_ID)

    metrics_sql, metrics_params = builder.build_session_metrics_query([SESSION_A])
    metrics_rows = _execute_chdb(chdb, metrics_sql, metrics_params, rows)
    assert len(metrics_rows) == 1
    assert int(metrics_rows[0]["trace_count"]) == 2
    assert int(metrics_rows[0]["total_tokens"]) == 260
    assert metrics_rows[0]["total_cost"] == pytest.approx(0.00156, rel=1e-9)

    user_sql, user_params = builder.build_user_stats_query(USER_A)
    user_rows = _execute_chdb(chdb, user_sql, user_params, rows)
    assert len(user_rows) == 1
    assert int(user_rows[0]["session_count"]) == 1
    assert int(user_rows[0]["total_tokens"]) == 260
    assert user_rows[0]["total_cost"] == pytest.approx(0.00156, rel=1e-9)

    nav_sql, nav_params = builder.build_session_navigation_query()
    nav_rows = _execute_chdb(chdb, nav_sql, nav_params, rows)
    assert len(nav_rows) == 1
    assert int(nav_rows[0]["trace_count"]) == 2
    assert int(nav_rows[0]["total_tokens"]) == 260
    assert nav_rows[0]["total_cost"] == pytest.approx(0.00156, rel=1e-9)
    assert nav_rows[0]["first_message"] == "hello-agent"
    assert nav_rows[0]["last_message"] == "hello-pydantic"


def test_nonadditive_contribution_none_summary_excluded_across_all_three_queries():
    chdb = pytest.importorskip("chdb")
    rows = [
        _span_row(
            trace_id="t-none",
            span_id="agent-none",
            parent_span_id="",
            name="invoke_agent",
            observation_type="agent",
            cost=0.00999,
            total_tokens=999,
            prompt_tokens=500,
            completion_tokens=499,
            input_text="turn-input",
            attrs_string={
                "gen_ai.operation.name": "invoke_agent",
                "fi.usage.contribution": "none",
            },
        ),
        _span_row(
            trace_id="t-none",
            span_id="llm-1",
            parent_span_id="agent-none",
            observation_type="llm",
            cost=0.0004,
            total_tokens=120,
            prompt_tokens=80,
            completion_tokens=40,
        ),
    ]

    builder = SessionAnalyticsQueryBuilderV2(project_id=PROJECT_ID)

    for sql, params in (
        builder.build_session_metrics_query([SESSION_A]),
        builder.build_user_stats_query(USER_A),
        builder.build_session_navigation_query(),
    ):
        result = _execute_chdb(chdb, sql, params, rows)
        assert len(result) == 1
        assert int(result[0]["total_tokens"]) == 120
        assert result[0]["total_cost"] == pytest.approx(0.0004, rel=1e-9)


def test_parent_only_and_partial_traces_preserve_usage():
    chdb = pytest.importorskip("chdb")
    rows = [
        _span_row(
            trace_id="t-parent-only",
            span_id="agent-solo",
            parent_span_id="",
            name="invoke_agent",
            observation_type="agent",
            cost=0.002,
            total_tokens=90,
            prompt_tokens=60,
            completion_tokens=30,
            attrs_string={"gen_ai.operation.name": "invoke_agent"},
        ),
        _span_row(
            trace_id="t-partial",
            span_id="agent-part",
            parent_span_id="",
            name="invoke_agent",
            observation_type="agent",
            start_time="2026-07-01 10:02:00.000000",
            cost=0.00056,
            total_tokens=160,
            prompt_tokens=100,
            completion_tokens=60,
            attrs_string={"gen_ai.operation.name": "invoke_agent"},
        ),
        _span_row(
            trace_id="t-partial",
            span_id="chat-part",
            parent_span_id="agent-part",
            observation_type="llm",
            start_time="2026-07-01 10:02:01.000000",
            cost=0.00028,
            total_tokens=80,
            prompt_tokens=50,
            completion_tokens=30,
        ),
    ]

    builder = SessionAnalyticsQueryBuilderV2(project_id=PROJECT_ID)
    metrics_sql, metrics_params = builder.build_session_metrics_query([SESSION_A])
    result = _execute_chdb(chdb, metrics_sql, metrics_params, rows)
    assert len(result) == 1
    assert int(result[0]["trace_count"]) == 2
    assert int(result[0]["total_tokens"]) == 330
    assert result[0]["total_cost"] == pytest.approx(0.00284, rel=1e-9)


def test_nested_agents_mixed_models_and_replay_dedup_stay_independent():
    chdb = pytest.importorskip("chdb")
    rows = [
        _span_row(
            trace_id="t-nested",
            span_id="outer",
            parent_span_id="",
            name="invoke_agent",
            observation_type="agent",
            cost=0.004,
            total_tokens=160,
            prompt_tokens=110,
            completion_tokens=50,
            input_text="nested-root",
            attrs_string={"gen_ai.operation.name": "invoke_agent"},
        ),
        _span_row(
            trace_id="t-nested",
            span_id="inner",
            parent_span_id="outer",
            name="invoke_agent",
            observation_type="agent",
            cost=0.004,
            total_tokens=160,
            prompt_tokens=110,
            completion_tokens=50,
            attrs_string={"gen_ai.operation.name": "invoke_agent"},
        ),
        _span_row(
            trace_id="t-nested",
            span_id="chat-a",
            parent_span_id="inner",
            observation_type="llm",
            cost=0.999,
            total_tokens=999,
            prompt_tokens=900,
            completion_tokens=99,
            version=1,
        ),
        _span_row(
            trace_id="t-nested",
            span_id="chat-a",
            parent_span_id="inner",
            observation_type="llm",
            cost=0.001,
            total_tokens=100,
            prompt_tokens=70,
            completion_tokens=30,
            version=2,
        ),
        _span_row(
            trace_id="t-nested",
            span_id="chat-b",
            parent_span_id="inner",
            observation_type="llm",
            cost=0.003,
            total_tokens=60,
            prompt_tokens=40,
            completion_tokens=20,
            version=1,
        ),
        _span_row(
            trace_id="t-deleted",
            span_id="gone-1",
            parent_span_id="",
            observation_type="llm",
            cost=5.0,
            total_tokens=5000,
            prompt_tokens=4000,
            completion_tokens=1000,
            version=1,
            is_deleted=0,
        ),
        _span_row(
            trace_id="t-deleted",
            span_id="gone-1",
            parent_span_id="",
            observation_type="llm",
            cost=5.0,
            total_tokens=5000,
            prompt_tokens=4000,
            completion_tokens=1000,
            version=2,
            is_deleted=1,
        ),
    ]

    builder = SessionAnalyticsQueryBuilderV2(project_id=PROJECT_ID)
    for sql, params in (
        builder.build_session_metrics_query([SESSION_A]),
        builder.build_user_stats_query(USER_A),
        builder.build_session_navigation_query(),
    ):
        result = _execute_chdb(chdb, sql, params, rows)
        assert len(result) == 1
        assert int(result[0]["total_tokens"]) == 160
        assert result[0]["total_cost"] == pytest.approx(0.004, rel=1e-9)


def test_unknown_cost_remaps_and_empty_user_stats():
    chdb = pytest.importorskip("chdb")
    rows = [
        _span_row(
            trace_id="t-known",
            span_id="llm-known",
            trace_session_id=SESSION_OLD,
            end_user_id=USER_OLD,
            cost=0.002,
            total_tokens=50,
            prompt_tokens=30,
            completion_tokens=20,
        ),
        _span_row(
            trace_id="t-unknown",
            span_id="llm-unknown",
            trace_session_id=SESSION_B,
            end_user_id=USER_A,
            cost=0.0,
            total_tokens=75,
            prompt_tokens=50,
            completion_tokens=25,
            attrs_string={"fi.cost.kind": "unknown"},
        ),
        _span_row(
            trace_id="t-nil-sess",
            span_id="llm-nil",
            trace_session_id=NIL_UUID,
            end_user_id=USER_A,
            cost=0.001,
            total_tokens=25,
            prompt_tokens=15,
            completion_tokens=10,
        ),
    ]

    builder = SessionAnalyticsQueryBuilderV2(project_id=PROJECT_ID)

    metrics_sql, metrics_params = builder.build_session_metrics_query(
        [SESSION_A, SESSION_B]
    )
    metrics_rows = _execute_chdb(
        chdb,
        metrics_sql,
        metrics_params,
        rows,
        session_remaps=[(SESSION_A, SESSION_OLD)],
    )
    by_session = {row["trace_session_id"]: row for row in metrics_rows}
    assert int(by_session[SESSION_A]["total_tokens"]) == 50
    assert by_session[SESSION_A]["total_cost"] == pytest.approx(0.002, rel=1e-9)
    assert int(by_session[SESSION_B]["total_tokens"]) == 75
    assert by_session[SESSION_B]["total_cost"] is None

    user_sql, user_params = builder.build_user_stats_query(USER_A)
    user_rows = _execute_chdb(
        chdb,
        user_sql,
        user_params,
        rows,
        session_remaps=[(SESSION_A, SESSION_OLD)],
        user_remaps=[(USER_A, USER_OLD)],
    )
    assert len(user_rows) == 1
    assert int(user_rows[0]["session_count"]) == 2
    assert int(user_rows[0]["total_tokens"]) == 150
    assert user_rows[0]["total_cost"] is None

    empty_sql, empty_params = builder.build_user_stats_query(USER_EMPTY)
    empty_rows = _execute_chdb(chdb, empty_sql, empty_params, rows)
    assert len(empty_rows) == 1
    assert int(empty_rows[0]["session_count"]) == 0
    assert int(empty_rows[0]["total_tokens"]) == 0
    assert empty_rows[0]["total_cost"] == 0.0
