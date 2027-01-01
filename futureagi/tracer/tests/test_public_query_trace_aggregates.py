"""Trace-level aggregation, filtering, and sorting on the public Observe API."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from conftest import (
    _ch_test_apply_v2_schema,
    _ch_test_native_client,
    _ch_test_owned_database,
)
from tracer.services.clickhouse.query_builders.trace_usage import (
    deterministic_sum_sql,
)
from tracer.services.clickhouse.read_budget import ReadDeadline
from tracer.services.public_query import service
from tracer.services.public_query.builder import PublicObserveQueryBuilder
from tracer.services.public_query.fields import (
    RUNS,
    THREADS,
    TRACE_FIELDS,
    TRACES,
    parse_order,
)
from tracer.services.public_query.translator import compile_public_filter

PROJECT = uuid.uuid4()
PROJECT_ID = str(PROJECT)
START = datetime(2026, 11, 1, tzinfo=UTC)
END = START + timedelta(days=10)


def _trace_builder(
    expression: str | None = None,
    *,
    start: datetime = START,
    end: datetime = END,
) -> PublicObserveQueryBuilder:
    filters = compile_public_filter(TRACES, expression, start_time=start, end_time=end)
    return PublicObserveQueryBuilder(project_id=PROJECT_ID, filters=filters)


# --------------------------------------------------------------------------- #
# Unit tests: SQL generation, filter partitioning, sorting, serialization
# --------------------------------------------------------------------------- #


@pytest.mark.unit
def test_traces_page_and_detail_share_trace_aggregate_subquery():
    builder = _trace_builder()
    list_sql, _ = builder.build_public_traces_page(
        order=parse_order(TRACES, "-start_time"),
        keyset=None,
        limit=20,
    )
    detail_sql, detail_params = builder.build_public_trace("trace-abc")
    expected_cost_sql = deterministic_sum_sql(
        "if(attrs_string['fi.usage.contribution'] != 'none', cost, 0.0)"
    )

    for sql in (list_sql, detail_sql):
        assert "GROUP BY project_id, trace_id" in sql
        assert "HAVING countIf(parent_span_id = '') > 0" in sql
        assert expected_cost_sql in sql
        assert (
            "sumIf(total_tokens, attrs_string['fi.usage.contribution'] != 'none')"
            in sql
        )
        assert (
            "sumIf(prompt_tokens, attrs_string['fi.usage.contribution'] != 'none')"
            in sql
        )
        assert (
            "sumIf(completion_tokens, attrs_string['fi.usage.contribution'] != 'none')"
            in sql
        )
        assert "countIf(upperUTF8(toString(status)) = 'ERROR')" in sql
        assert "if(_trace_has_error > 0, 'ERROR', toString(_trace_root.7))" in sql
        assert "_trace_first_llm_model" in sql
        assert "_trace_first_llm_provider" in sql
        assert "_public_trace_agg" in sql
        assert "_peerdb_is_deleted" not in sql

    assert "latest_window_traces" in list_sql
    assert "SELECT DISTINCT trace_id FROM" in list_sql
    assert detail_params == {
        "project_id": PROJECT_ID,
        "public_trace_id": "trace-abc",
    }


@pytest.mark.unit
@pytest.mark.parametrize(
    ("expression", "expected_fragment", "expected_param"),
    [
        ("gt(cost, 0)", "AND cost > %(", 0),
        ("gte(cost, 0.005)", "AND cost >= %(", 0.005),
        ("gt(tokens, 100)", "AND total_tokens > %(", 100),
        ("gte(total_tokens, 500)", "AND total_tokens >= %(", 500),
        ("gt(prompt_tokens, 50)", "AND prompt_tokens > %(", 50),
        ("lte(completion_tokens, 200)", "AND completion_tokens <= %(", 200),
        ("eq(error, true)", "AND lowerUTF8(toString(status)) = %(", "error"),
        ("eq(error, false)", "AND lowerUTF8(toString(status)) != %(", "error"),
        ("neq(error, true)", "AND lowerUTF8(toString(status)) != %(", "error"),
        ("neq(error, false)", "AND lowerUTF8(toString(status)) = %(", "error"),
        ('eq(status, "ERROR")', "AND lowerUTF8(toString(status)) = %(", "error"),
        ('eq(status, "error")', "AND lowerUTF8(toString(status)) = %(", "error"),
        ('neq(status, "ERROR")', "AND lowerUTF8(toString(status)) != %(", "error"),
        ('eq(status, "OK")', "AND lowerUTF8(toString(status)) = %(", "ok"),
        (
            'in(status, ["ERROR", "OK"])',
            "AND lowerUTF8(toString(status)) IN %(",
            ("error", "ok"),
        ),
    ],
)
def test_trace_aggregate_filters_evaluate_on_aggregated_row(
    expression, expected_fragment, expected_param
):
    builder = _trace_builder(expression)
    where_sql = builder._filter_sql(trace_mode=True)

    assert expected_fragment in where_sql
    assert "parent_span_id IS NULL OR parent_span_id = ''" not in where_sql
    assert "SELECT trace_id FROM" not in where_sql
    assert expected_param in builder.params.values()


@pytest.mark.unit
def test_trace_aggregate_filters_combine_cleanly_with_any_span_and_attr_filters():
    expr = (
        'and(gt(cost, 0), eq(error, true), eq(model, "gpt-4o"), '
        'eq(attributes.cost, 5), eq(attributes.status, "custom"))'
    )
    builder = _trace_builder(expr)
    where_sql = builder._filter_sql(trace_mode=True)

    assert "AND cost > %(" in where_sql
    assert "AND lowerUTF8(toString(status)) = %(" in where_sql
    assert "trace_id IN (" in where_sql
    assert "attrs_number[" in where_sql
    assert "attrs_string[" in where_sql
    assert "cost" in builder.params.values()
    assert "status" in builder.params.values()
    assert "custom" in builder.params.values()
    assert "start_time >= %(start_date)s - INTERVAL 1 DAY" in where_sql
    assert "start_time < %(end_date)s + INTERVAL 1 DAY" in where_sql
    assert builder.public_time_slices(
        order=parse_order(TRACES, "-start_time"),
        keyset=None,
        roots_only=True,
    ) == [None]


@pytest.mark.unit
def test_trace_aggregate_filters_preserve_time_slicing_without_subqueries():
    slices = _trace_builder("and(gt(cost, 0), eq(error, true))").public_time_slices(
        order=parse_order(TRACES, "-start_time"),
        keyset=None,
        roots_only=True,
    )

    assert len(slices) == 4
    assert slices[0] is not None


@pytest.mark.unit
@pytest.mark.parametrize(
    ("order_token", "expected_column", "expected_direction"),
    [
        ("cost", "cost", "ASC"),
        ("-cost", "cost", "DESC"),
        ("total_tokens", "total_tokens", "ASC"),
        ("-total_tokens", "total_tokens", "DESC"),
        ("-tokens", "total_tokens", "DESC"),
    ],
)
def test_traces_page_orders_and_paginates_on_aggregated_metrics(
    order_token, expected_column, expected_direction
):
    builder = _trace_builder("gt(cost, 0)")
    keyset = (0.01, 1_762_000_000_000_000, "tr-1", "sp-1", "agent", "svc")
    sql, params = builder.build_public_traces_page(
        order=parse_order(TRACES, order_token),
        keyset=keyset,
        limit=10,
    )

    assert f"{expected_column} AS public_sort_key" in sql
    assert f"ORDER BY {expected_column} {expected_direction}" in sql
    comparator = "<" if expected_direction == "DESC" else ">"
    assert (
        f"AND ({expected_column}, toUnixTimestamp64Micro(start_time), trace_id, "
        f"id, observation_type, service_name) {comparator}" in sql
    )
    assert params["public_keyset_0"] == 0.01


@pytest.mark.unit
def test_runs_and_threads_keep_their_own_semantics():
    run_filters = compile_public_filter(
        RUNS,
        "and(gt(cost, 0), eq(error, true))",
        start_time=START,
        end_time=END,
    )
    run_builder = PublicObserveQueryBuilder(project_id=PROJECT_ID, filters=run_filters)
    run_sql, _ = run_builder.build_public_runs_page(
        order=parse_order(RUNS, "-cost"),
        keyset=None,
        limit=20,
    )
    assert "_public_trace_agg" not in run_sql
    assert "public_trace_agg_" not in run_sql
    assert "HAVING countIf(parent_span_id = '') > 0" not in run_sql

    thread_filters = compile_public_filter(
        THREADS,
        "gt(cost, 0)",
        start_time=START,
        end_time=END,
    )
    thread_builder = PublicObserveQueryBuilder(
        project_id=PROJECT_ID, filters=thread_filters
    )
    thread_sql, _ = thread_builder.build_public_threads_page(
        order=parse_order(THREADS, "-cost"),
        keyset=None,
        limit=20,
    )
    assert "GROUP BY trace_session_id" in thread_sql
    assert "_public_trace_agg" not in thread_sql


@pytest.mark.unit
def test_metrics_use_lightweight_roots_unless_trace_aggregate_filters_present():
    plain_builder = _trace_builder()
    plain_sql, _ = plain_builder.build_public_daily_traces(
        page_start=START, page_end=END
    )
    assert "_public_trace_agg" not in plain_sql
    assert "attrs_string" not in plain_sql
    assert "latest_window_traces" not in plain_sql

    agg_builder = _trace_builder("and(gt(cost, 0), eq(error, true))")
    agg_sql, _ = agg_builder.build_public_daily_traces(page_start=START, page_end=END)
    assert "_public_trace_agg" in agg_sql
    assert "latest_window_traces" in agg_sql
    assert "AND cost > %(" in agg_sql
    assert "AND lowerUTF8(toString(status)) = %(" in agg_sql


@pytest.mark.unit
def test_trace_record_and_get_resource_preserve_public_trace_schema(monkeypatch):
    row = {
        "project_id": PROJECT_ID,
        "id": "root-span-1",
        "trace_id": "trace-1",
        "parent_span_id": "",
        "trace_session_id": None,
        "name": "agent_workflow",
        "observation_type": "agent",
        "service_name": "app",
        "status": "ERROR",
        "status_message": "tool timed out",
        "start_time": START,
        "end_time": START + timedelta(seconds=1),
        "latency_ms": 1000,
        "model": "gpt-4o",
        "provider": "openai",
        "prompt_tokens": 1600,
        "completion_tokens": 900,
        "total_tokens": 2500,
        "cost": 0.008,
        "tags": "[]",
        "public_start_us": 1_761_955_200_000_000,
    }
    monkeypatch.setattr(service, "saved_tags_enabled", lambda: False)

    def fake_execute(query, params, deadline=None):
        if "public_trace_id" in params:
            return [row]
        return []

    monkeypatch.setattr(service, "_execute", fake_execute)
    project = SimpleNamespace(id=PROJECT)
    record = service.get_resource(project, TRACES, "trace-1")

    assert record is not None
    assert tuple(record.keys()) == TRACE_FIELDS
    assert record["id"] == "trace-1"
    assert record["root_run_id"] == "root-span-1"
    assert record["status"] == "ERROR"
    assert record["status_message"] == "tool timed out"
    assert record["error"] is True
    assert record["model"] == "gpt-4o"
    assert record["provider"] == "openai"
    assert record["prompt_tokens"] == 1600
    assert record["completion_tokens"] == 900
    assert record["total_tokens"] == 2500
    assert record["cost"] == pytest.approx(0.008)


# --------------------------------------------------------------------------- #
# Integration tests on ClickHouse 25.3
# --------------------------------------------------------------------------- #


MULTI_ERROR = str(uuid.uuid4())
MULTI_OK_NONADDITIVE = str(uuid.uuid4())
SINGLE_OK = str(uuid.uuid4())
ZERO_COST_RECOVERED = str(uuid.uuid4())


def _span_row(
    trace_id: str,
    start: datetime,
    *,
    span_id: str,
    parent: str = "",
    name: str = "step",
    obs_type: str = "llm",
    status: str = "OK",
    status_message: str = "",
    model: str = "",
    provider: str = "",
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: int = 0,
    cost: float = 0.0,
    attrs_string: dict[str, str] | None = None,
    version: int = 1,
    deleted: int = 0,
) -> dict:
    return {
        "project_id": PROJECT,
        "observation_type": obs_type,
        "service_name": "svc",
        "start_time": start,
        "trace_id": trace_id,
        "id": span_id,
        "parent_span_id": parent,
        "name": name,
        "end_time": start + timedelta(milliseconds=100),
        "latency_ms": 100,
        "status": status,
        "status_message": status_message,
        "model": model,
        "provider": provider,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "cost": cost,
        "attrs_string": attrs_string or {},
        "created_at": start,
        "is_deleted": deleted,
        "_version": version,
    }


def _seed_traces():
    t0 = END - timedelta(hours=3)
    first = [
        # Multi-step agent trace: OK wrapper root, 2 LLM children, 1 ERROR tool.
        _span_row(
            MULTI_ERROR,
            t0,
            span_id="me-root",
            name="agent_root",
            obs_type="agent",
            status="OK",
        ),
        _span_row(
            MULTI_ERROR,
            t0 + timedelta(seconds=1),
            span_id="me-llm-1",
            parent="me-root",
            name="plan",
            obs_type="llm",
            model="gpt-4o",
            provider="openai",
            prompt_tokens=1000,
            completion_tokens=500,
            total_tokens=1500,
            cost=0.005,
        ),
        _span_row(
            MULTI_ERROR,
            t0 + timedelta(hours=1, minutes=5),
            span_id="me-llm-2",
            parent="me-root",
            name="summarize",
            obs_type="llm",
            model="gpt-4o-mini",
            provider="openai",
            prompt_tokens=600,
            completion_tokens=400,
            total_tokens=1000,
            cost=0.003,
        ),
        _span_row(
            MULTI_ERROR,
            t0 + timedelta(seconds=3),
            span_id="me-tool",
            parent="me-root",
            name="lookup",
            obs_type="tool",
            status="ERROR",
            status_message="tool timed out",
        ),
        # Multi-step clean trace with non-additive wrapper root (must not double count).
        _span_row(
            MULTI_OK_NONADDITIVE,
            t0 + timedelta(minutes=10),
            span_id="mo-root",
            name="wrapper_agent",
            obs_type="agent",
            prompt_tokens=200,
            completion_tokens=100,
            total_tokens=300,
            cost=0.002,
            attrs_string={"fi.usage.contribution": "none"},
        ),
        _span_row(
            MULTI_OK_NONADDITIVE,
            t0 + timedelta(minutes=10, seconds=1),
            span_id="mo-llm",
            parent="mo-root",
            name="answer",
            obs_type="llm",
            model="claude-3-5-sonnet",
            provider="anthropic",
            prompt_tokens=200,
            completion_tokens=100,
            total_tokens=300,
            cost=0.002,
        ),
        # Single-span LLM trace (in the newest 2h slice).
        _span_row(
            SINGLE_OK,
            END - timedelta(minutes=30),
            span_id="so-root",
            name="direct_llm",
            obs_type="llm",
            model="gpt-4o",
            provider="openai",
            prompt_tokens=80,
            completion_tokens=20,
            total_tokens=100,
            cost=0.001,
        ),
        # Zero-cost trace whose earlier error and cost spans were superseded/deleted.
        _span_row(
            ZERO_COST_RECOVERED,
            t0 + timedelta(minutes=30),
            span_id="zc-root",
            name="chain_root",
            obs_type="chain",
            status="OK",
        ),
        _span_row(
            ZERO_COST_RECOVERED,
            t0 + timedelta(minutes=30, seconds=1),
            span_id="zc-tool",
            parent="zc-root",
            name="retryable_tool",
            obs_type="tool",
            status="ERROR",
            status_message="transient error",
            version=1,
        ),
        _span_row(
            ZERO_COST_RECOVERED,
            t0 + timedelta(minutes=30, seconds=2),
            span_id="zc-deleted",
            parent="zc-root",
            name="deleted_span",
            obs_type="llm",
            status="ERROR",
            model="deleted-model",
            prompt_tokens=500,
            completion_tokens=500,
            total_tokens=1000,
            cost=9.99,
            version=1,
        ),
    ]
    second = [
        _span_row(
            ZERO_COST_RECOVERED,
            t0 + timedelta(minutes=30, seconds=1),
            span_id="zc-tool",
            parent="zc-root",
            name="retryable_tool",
            obs_type="tool",
            status="OK",
            version=2,
        ),
        _span_row(
            ZERO_COST_RECOVERED,
            t0 + timedelta(minutes=30, seconds=2),
            span_id="zc-deleted",
            parent="zc-root",
            name="deleted_span",
            obs_type="llm",
            status="ERROR",
            model="deleted-model",
            prompt_tokens=500,
            completion_tokens=500,
            total_tokens=1000,
            cost=9.99,
            version=2,
            deleted=1,
        ),
    ]
    return first, second


@pytest.fixture(scope="module")
def trace_agg_ch():
    with _ch_test_owned_database("test_public_trace_agg_") as database:
        _ch_test_apply_v2_schema(database)
        with _ch_test_native_client(database=database) as client:
            client.execute("SYSTEM STOP MERGES spans")
            for rows in _seed_traces():
                columns = ", ".join(rows[0])
                client.execute(f"INSERT INTO spans ({columns}) VALUES", rows)
            yield client


@pytest.fixture
def ch_execute(trace_agg_ch, monkeypatch):
    def execute(query, params, deadline=None):
        rows, columns = trace_agg_ch.execute(query, params, with_column_types=True)
        names = [name for name, _type in columns]
        return [dict(zip(names, row, strict=True)) for row in rows]

    monkeypatch.setattr(service, "_execute", execute)
    return execute


def _list_traces(
    expression: str | None = None,
    *,
    order: str = "-start_time",
    limit: int = 50,
) -> list[dict]:
    builder = _trace_builder(expression)
    rows = service._page_rows(
        builder,
        TRACES,
        order=parse_order(TRACES, order),
        keyset=None,
        limit=limit,
        deadline=ReadDeadline.start(60_000),
    )
    return [service._trace_record(row, None, None, TRACE_FIELDS) for row in rows]


def _detail_trace(trace_id: str) -> dict:
    builder = _trace_builder()
    rows = service._execute(*builder.build_public_trace(trace_id))
    assert len(rows) == 1
    return service._trace_record(rows[0], None, None, TRACE_FIELDS)


@pytest.mark.integration
def test_ch25_multi_step_trace_list_and_detail_return_aggregated_metrics(ch_execute):
    listed = {row["id"]: row for row in _list_traces()}

    assert set(listed) == {
        MULTI_ERROR,
        MULTI_OK_NONADDITIVE,
        SINGLE_OK,
        ZERO_COST_RECOVERED,
    }

    multi_err = listed[MULTI_ERROR]
    assert multi_err["root_run_id"] == "me-root"
    assert multi_err["cost"] == pytest.approx(0.008)
    assert multi_err["prompt_tokens"] == 1600
    assert multi_err["completion_tokens"] == 900
    assert multi_err["total_tokens"] == 2500
    assert multi_err["model"] == "gpt-4o"
    assert multi_err["provider"] == "openai"
    assert multi_err["status"] == "ERROR"
    assert multi_err["status_message"] == "tool timed out"
    assert multi_err["error"] is True

    multi_ok = listed[MULTI_OK_NONADDITIVE]
    assert multi_ok["cost"] == pytest.approx(0.002)
    assert multi_ok["prompt_tokens"] == 200
    assert multi_ok["completion_tokens"] == 100
    assert multi_ok["total_tokens"] == 300
    assert multi_ok["model"] == "claude-3-5-sonnet"
    assert multi_ok["provider"] == "anthropic"
    assert multi_ok["status"] == "OK"
    assert multi_ok["error"] is False

    single = listed[SINGLE_OK]
    assert single["cost"] == pytest.approx(0.001)
    assert single["total_tokens"] == 100
    assert single["model"] == "gpt-4o"
    assert single["provider"] == "openai"
    assert single["status"] == "OK"
    assert single["error"] is False

    recovered = listed[ZERO_COST_RECOVERED]
    assert recovered["cost"] == pytest.approx(0.0)
    assert recovered["total_tokens"] == 0
    assert recovered["model"] is None
    assert recovered["provider"] is None
    assert recovered["status"] == "OK"
    assert recovered["error"] is False

    for trace_id, expected in listed.items():
        assert _detail_trace(trace_id) == expected


@pytest.mark.integration
@pytest.mark.parametrize(
    ("expression", "expected_ids"),
    [
        ("gt(cost, 0)", {MULTI_ERROR, MULTI_OK_NONADDITIVE, SINGLE_OK}),
        ("gt(cost, 0.005)", {MULTI_ERROR}),
        ("eq(error, true)", {MULTI_ERROR}),
        ("eq(error, false)", {MULTI_OK_NONADDITIVE, SINGLE_OK, ZERO_COST_RECOVERED}),
        ('eq(status, "ERROR")', {MULTI_ERROR}),
        ('eq(status, "error")', {MULTI_ERROR}),
        (
            'neq(status, "ERROR")',
            {MULTI_OK_NONADDITIVE, SINGLE_OK, ZERO_COST_RECOVERED},
        ),
        (
            'eq(status, "OK")',
            {MULTI_OK_NONADDITIVE, SINGLE_OK, ZERO_COST_RECOVERED},
        ),
        (
            'in(status, ["ERROR", "OK"])',
            {MULTI_ERROR, MULTI_OK_NONADDITIVE, SINGLE_OK, ZERO_COST_RECOVERED},
        ),
        ("gte(total_tokens, 300)", {MULTI_ERROR, MULTI_OK_NONADDITIVE}),
        ("gt(prompt_tokens, 500)", {MULTI_ERROR}),
        ("and(gt(cost, 0), eq(error, true))", {MULTI_ERROR}),
        ('and(gt(cost, 0), eq(model, "gpt-4o-mini"))', {MULTI_ERROR}),
    ],
)
def test_ch25_trace_filters_match_aggregated_values(
    ch_execute, expression, expected_ids
):
    rows = _list_traces(expression)
    assert {row["id"] for row in rows} == expected_ids


@pytest.mark.integration
@pytest.mark.parametrize(
    ("order_token", "expected_order"),
    [
        ("-cost", [MULTI_ERROR, MULTI_OK_NONADDITIVE, SINGLE_OK, ZERO_COST_RECOVERED]),
        ("cost", [ZERO_COST_RECOVERED, SINGLE_OK, MULTI_OK_NONADDITIVE, MULTI_ERROR]),
        (
            "-total_tokens",
            [MULTI_ERROR, MULTI_OK_NONADDITIVE, SINGLE_OK, ZERO_COST_RECOVERED],
        ),
        (
            "total_tokens",
            [ZERO_COST_RECOVERED, SINGLE_OK, MULTI_OK_NONADDITIVE, MULTI_ERROR],
        ),
    ],
)
def test_ch25_trace_sort_and_keyset_pagination_use_aggregated_metrics(
    ch_execute, order_token, expected_order
):
    order = parse_order(TRACES, order_token)
    builder = _trace_builder()
    walked_ids: list[str] = []
    keyset = None
    page_size = 2
    while True:
        page = service._page_rows(
            builder,
            TRACES,
            order=order,
            keyset=keyset,
            limit=page_size + 1,
            deadline=ReadDeadline.start(60_000),
        )
        walked_ids.extend(row["trace_id"] for row in page[:page_size])
        if len(page) <= page_size:
            break
        keyset = service._check_keyset(
            TRACES, order, service._row_keyset(TRACES, page[page_size - 1])
        )

    assert walked_ids == expected_order


@pytest.mark.integration
def test_ch25_runs_filters_remain_span_level(ch_execute):
    filters = compile_public_filter(
        RUNS,
        "eq(error, true)",
        start_time=START,
        end_time=END,
    )
    builder = PublicObserveQueryBuilder(project_id=PROJECT_ID, filters=filters)
    rows = service._page_rows(
        builder,
        RUNS,
        order=parse_order(RUNS, "-start_time"),
        keyset=None,
        limit=20,
        deadline=ReadDeadline.start(60_000),
    )

    assert [row["id"] for row in rows] == ["me-tool"]


@pytest.mark.integration
def test_ch25_post_window_child_span_matches_list_detail_and_filters(
    trace_agg_ch, ch_execute
):
    late_trace = str(uuid.uuid4())
    win_start = END + timedelta(days=4)
    win_end = win_start + timedelta(minutes=55)
    wide_start = win_end - timedelta(days=3)
    root_at = win_start + timedelta(minutes=50)
    late_child_at = win_end + timedelta(hours=1, minutes=15)

    rows = [
        _span_row(
            late_trace,
            root_at,
            span_id="lc-root",
            name="long_running_root",
            obs_type="agent",
            status="OK",
        ),
        _span_row(
            late_trace,
            late_child_at,
            span_id="lc-llm",
            parent="lc-root",
            name="late_llm_step",
            obs_type="llm",
            status="ERROR",
            status_message="late child timeout",
            model="gpt-4.1",
            provider="openai",
            prompt_tokens=400,
            completion_tokens=200,
            total_tokens=600,
            cost=0.007,
        ),
    ]
    columns = ", ".join(rows[0])
    trace_agg_ch.execute(f"INSERT INTO spans ({columns}) VALUES", rows)

    def _list_window(
        expression: str | None = None, *, start: datetime = win_start
    ) -> list[dict]:
        builder = _trace_builder(expression, start=start, end=win_end)
        page_rows = service._page_rows(
            builder,
            TRACES,
            order=parse_order(TRACES, "-start_time"),
            keyset=None,
            limit=20,
            deadline=ReadDeadline.start(60_000),
        )
        return [
            service._trace_record(row, None, None, TRACE_FIELDS) for row in page_rows
        ]

    # Short window exercises _window_traces_source_sql; 3-day window exercises
    # _slice_traces_source_sql. Both must include the post-window child span.
    for query_start in (win_start, wide_start):
        listed = _list_window(start=query_start)
        assert [row["id"] for row in listed] == [late_trace]
        record = listed[0]
        assert record["cost"] == pytest.approx(0.007)
        assert record["prompt_tokens"] == 400
        assert record["completion_tokens"] == 200
        assert record["total_tokens"] == 600
        assert record["model"] == "gpt-4.1"
        assert record["provider"] == "openai"
        assert record["status"] == "ERROR"
        assert record["status_message"] == "late child timeout"
        assert record["error"] is True
        assert _detail_trace(late_trace) == record

        by_cost = _list_window("gt(cost, 0.005)", start=query_start)
        assert [row["id"] for row in by_cost] == [late_trace]
        by_error = _list_window("eq(error, true)", start=query_start)
        assert [row["id"] for row in by_error] == [late_trace]
        combined = _list_window("and(gt(cost, 0), eq(error, true))", start=query_start)
        assert [row["id"] for row in combined] == [late_trace]
