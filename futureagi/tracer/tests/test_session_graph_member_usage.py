"""Sessions cost and token charts sum every live member span, as the list does.

Roots still define a session's membership, window, latency, trace count and
error flags. Cost and token sums come from a member usage pass over the same
latest-version rows without the root predicate, reduced per (session, trace)
by the Sessions list's own reducer and joined onto the root aggregate by
session id. These are statement-shape and bound contracts; the live numbers
are in ``test_session_graph_member_usage_ch25``.
"""

import re
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from clickhouse_driver.errors import ErrorCodes, ServerException
from django.test import override_settings

from tracer.services.clickhouse import exact_graph_reads as graph
from tracer.services.clickhouse.query_builders.trace_usage import usage_aggregate_sql
from tracer.services.clickhouse.read_budget import is_read_budget_error
from tracer.services.clickhouse.v2.query_builders.session_list import (
    SessionListQueryBuilderV2,
)

pytestmark = pytest.mark.unit
PROJECT = "22222222-2222-4222-8222-222222222222"
START = datetime(2026, 8, 28, 22, 36, 52)
END = datetime(2026, 9, 5, 6, 59, 59)
USAGE_METRICS = (
    "tokens",
    "total_tokens",
    "prompt_tokens",
    "input_tokens",
    "completion_tokens",
    "output_tokens",
    "cost",
    "total_cost",
)
OTHER_METRICS = (
    "latency",
    "traffic",
    "session_count",
    "error_rate",
    "avg_duration",
    "avg_traces_per_session",
)


def _window():
    return {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [START, END],
        },
    }


def _system(column, op, value, filter_type="number"):
    return {
        "column_id": column,
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": filter_type,
            "filter_op": op,
            "filter_value": value,
        },
    }


def _attribute():
    return {
        "column_id": "company_id",
        "filter_config": {
            "col_type": "SPAN_ATTRIBUTE",
            "filter_type": "text",
            "filter_op": "in",
            "filter_value": ["10000001"],
        },
    }


def _source(filters=None, **kwargs):
    options = {
        "project_id": PROJECT,
        "filters": [_window()] if filters is None else filters,
        "start_date": START,
        "end_date": END,
        "include_trace_ids": False,
        "anchor_by_session_start": True,
        "member_usage": True,
        **kwargs,
    }
    return graph._session_aggregate_source_sql(**options)


def _compact(sql):
    return " ".join(sql.split())


def _between(sql, start, end):
    return sql.split(start, 1)[1].split(end, 1)[0]


def _member_rows(sql):
    return _between(
        sql, "session_member_usage_rows AS (", "session_member_trace_usage AS ("
    )


def _root_aggregate(sql):
    head = sql.split(") AS root_sessions", 1)[0]
    return head.rsplit("FROM (\n    SELECT", 1)[1]


# ---------------------------------------------------------------------------
# Statement shape
# ---------------------------------------------------------------------------


def test_member_pass_reads_latest_live_rows_without_the_root_predicate():
    sql, params = _source()
    members = _member_rows(sql)
    compact = _compact(members)

    assert "FROM spans FINAL" in members
    assert "parent_span_id IS NULL" not in members
    assert "parent_span_id = ''" not in members
    assert "snapshot_members.is_deleted = 0" in compact
    assert (
        "snapshot_members.start_time >= "
        "fromUnixTimestamp64Micro(%(snapshot_start_date_us)s)" in compact
    )
    assert (
        "snapshot_members.start_time < "
        "fromUnixTimestamp64Micro(%(snapshot_end_date_us)s)" in compact
    )
    # Same tenant/hour PREWHERE as the roots; no other project is read.
    assert "PREWHERE project_id = toUUID(%(project_id)s)" in compact
    # Restricted to this statement's candidate sessions, resolved through
    # the member remap map.
    assert "LEFT JOIN member_ts_survivor_map AS member_ts_remap" in compact
    assert "IN ( SELECT session_id FROM candidate_sessions )" in compact
    # Every bound value is a named parameter of the one params dict.
    assert set(re.findall(r"%\(([^)]+)\)s", sql)) <= params.keys()


def test_roots_keep_the_root_predicate_and_no_longer_sum_usage():
    sql, _ = _source()
    roots = _root_aggregate(sql)

    assert "snapshot_roots.parent_span_id IS NULL" in roots
    assert "snapshot_roots.parent_span_id = ''" in roots
    assert "min(rs.start_time) AS session_start" in roots
    assert "uniqExact(rs.trace_id) AS session_traces" in roots
    for root_sum in ("sum(rs.cost)", "sum(rs.total_tokens)", "sum(rs.prompt_tokens)"):
        assert root_sum not in sql


def test_member_pass_reduces_each_trace_with_the_list_reducer():
    sql, _ = _source()

    trace_usage = SessionListQueryBuilderV2._member_trace_usage_select(
        "session_member_usage_rows"
    )
    assert f"session_member_trace_usage AS ({trace_usage})" in sql
    assert (
        usage_aggregate_sql(
            prefix="latest_",
            coverage="latest_usage_coverage",
            source_summary="latest_source_summary_present",
            materialized=True,
        )
        in sql
    )
    members = _compact(_member_rows(sql))
    for projection in (
        "member_rs.id AS latest_id",
        "member_rs.parent_span_id AS latest_parent_span_id",
        "member_rs.name AS latest_name",
        "member_rs.observation_type AS latest_observation_type",
        "ifNull(member_rs.cost, 0) AS latest_cost",
        "ifNull(member_rs.total_tokens, 0) AS latest_total_tokens",
        "ifNull(member_rs.prompt_tokens, 0) AS latest_prompt_tokens",
        "ifNull(member_rs.completion_tokens, 0) AS latest_completion_tokens",
        "AS latest_usage_coverage",
        "AS latest_source_summary_present",
    ):
        assert projection in members, projection
    # Unknown cost in any trace makes the session's cost unknown, as in the list.
    usage = _compact(_between(sql, "session_member_usage AS (", "\n    SELECT"))
    assert (
        "if(countIf(isNull(usage_cost)) > 0, CAST(NULL, 'Nullable(Float64)'), "
        "sum(usage_cost)) AS member_total_cost" in usage
    )
    assert "GROUP BY member_session_id" in usage


def test_member_usage_is_joined_onto_the_root_aggregate_by_session_id():
    sql, _ = _source()
    compact = _compact(sql)

    assert (
        ") AS root_sessions LEFT JOIN session_member_usage AS member_usage "
        "ON root_sessions.session_id = member_usage.member_session_id" in compact
    )
    for column in (
        "ifNull(member_usage.member_total_tokens, 0) AS session_total_tokens",
        "ifNull(member_usage.member_prompt_tokens, 0) AS session_prompt_tokens",
        "ifNull(member_usage.member_completion_tokens, 0) AS session_completion_tokens",
        "if(member_usage.member_usage_present = 1, member_usage.member_total_cost, "
        "CAST(0, 'Nullable(Float64)')) AS session_total_cost",
        "root_sessions.session_start AS session_start",
        "root_sessions.session_duration AS session_duration",
        "root_sessions.session_traces AS session_traces",
        "root_sessions.session_has_error AS session_has_error",
    ):
        assert column in compact, column


def test_without_the_member_pass_no_usage_column_is_exposed():
    sql, _ = _source(member_usage=False)

    assert "session_member_usage" not in sql
    for column in (
        "session_total_cost",
        "session_total_tokens",
        "session_prompt_tokens",
        "session_completion_tokens",
    ):
        assert column not in sql


@pytest.mark.parametrize("column", ["total_cost", "total_tokens"])
def test_a_usage_filter_turns_the_member_pass_on_and_filters_after_the_join(column):
    sql, params = _source(
        [_window(), _system(column, "greater_than", 0)], member_usage=False
    )
    compact = _compact(sql)

    assert "session_member_usage AS (" in sql
    expected = {
        "total_cost": "session_total_cost",
        "total_tokens": "session_total_tokens",
    }[column]
    filtered = compact.rsplit("AS session_member_usage_rows_filtered WHERE", 1)[1]
    assert f"{expected} > %(session_having_1)s" in filtered
    assert params["session_having_1"] == 0
    # The root aggregate keeps only the session-start anchor.
    roots = _compact(_root_aggregate(sql))
    assert "HAVING session_start >=" in roots
    assert expected not in roots


@pytest.mark.parametrize(
    "options",
    [
        {"include_trace_ids": True},
        {"lean_graph_source": True},
        {"use_scalar_witness": True, "filters": [_window(), _attribute()]},
        {
            "anchor_by_session_start": False,
            "candidate_trace_ids_param": "candidate_traces",
        },
        {"filters": [_window(), _system("first_message", "contains", "hi", "text")]},
    ],
    ids=["trace-ids", "lean", "scalar-witness", "candidate-traces", "messages"],
)
def test_every_caller_flag_path_carries_the_member_pass(options):
    sql, _ = _source(**options)
    compact = _compact(sql)

    assert "LEFT JOIN session_member_usage AS member_usage" in compact
    assert "FROM spans FINAL" in _member_rows(sql)
    if options.get("include_trace_ids"):
        assert "groupUniqArray(toString(rs.trace_id)) AS session_trace_ids" in sql
        assert "root_sessions.session_trace_ids AS session_trace_ids" in compact
    if "candidate_trace_ids_param" in options:
        assert "%(candidate_traces)s" in sql
    if options.get("use_scalar_witness"):
        assert "matching_scalar_sessions" in sql
    if "filters" in options and "first_message" in str(options["filters"]):
        assert "argMin(rs.input, rs.start_time) AS first_message" in sql
        assert "root_sessions.first_message AS first_message" in compact
        assert "first_message ILIKE %(session_having_1)s" in compact.rsplit(
            "session_member_usage_rows_filtered WHERE", 1
        )[1]


def test_lean_and_exact_candidates_resolve_members_through_one_map():
    lean, _ = _source(lean_graph_source=True)
    exact, _ = _source()

    for sql in (lean, exact):
        assert "member_physical_session_ids AS (" in sql
        assert "member_ts_survivor_map AS (" in sql
        # The member map is built from every session id of the window, not
        # from the candidates, so both statements attribute members alike.
        source = _between(sql, "member_physical_session_ids AS (", "\n    ),")
        assert "FINAL" not in source and "candidate" not in source
    assert _member_rows(lean) == _member_rows(exact)


@pytest.mark.parametrize(
    ("metric_id", "filters", "expected"),
    [
        *((metric, [_window()], True) for metric in USAGE_METRICS),
        *((metric, [_window()], False) for metric in OTHER_METRICS),
        ("latency", [_window(), _system("total_cost", "less_than", 1)], True),
        ("traffic", [_window(), _system("total_tokens", "greater_than", 1)], True),
        ("latency", [_window(), _system("duration", "greater_than", 1)], False),
        (
            "latency",
            [
                _window(),
                {
                    "column_id": "total_cost",
                    "filter_config": {
                        "col_type": "SPAN_ATTRIBUTE",
                        "filter_type": "number",
                        "filter_op": "greater_than",
                        "filter_value": 1,
                    },
                },
            ],
            False,
        ),
    ],
)
def test_one_predicate_decides_where_the_member_pass_exists(
    metric_id, filters, expected
):
    assert (
        graph.session_graph_needs_member_usage(metric_id=metric_id, filters=filters)
        is expected
    )


# ---------------------------------------------------------------------------
# Chart statement and NULL cost
# ---------------------------------------------------------------------------


class _Analytics:
    """Records each statement; a strict executor has no server-cap keywords."""

    def __init__(self, rows=None, errors=None, *, caps=False):
        self.calls = []
        self._rows = rows or []
        self._errors = list(errors or [])
        if caps:
            self.supports_server_rows_to_read_cap = True

    def execute_ch_query(self, query, params, *, timeout_ms, settings, **caps):
        self.calls.append(
            SimpleNamespace(query=query, params=dict(params), caps=dict(caps))
        )
        if self._errors:
            error = self._errors.pop(0)
            if error is not None:
                raise error
        return SimpleNamespace(
            data=[dict(row) for row in self._rows],
            columns=["time_bucket", "value", "primary_traffic"],
        )


class _StrictAnalytics(_Analytics):
    def execute_ch_query(self, query, params, *, timeout_ms, settings):
        return super().execute_ch_query(
            query, params, timeout_ms=timeout_ms, settings=settings
        )


def _read(analytics, metric_id, filters=None):
    return graph.read_exact_session_system_graph(
        analytics=analytics,
        project_id=PROJECT,
        filters=filters or [_window()],
        interval="day",
        metric_id=metric_id,
    )


@pytest.mark.parametrize("metric_id", USAGE_METRICS)
def test_cost_and_token_charts_read_the_member_sums(metric_id):
    analytics = _Analytics()

    _read(analytics, metric_id)

    (call,) = analytics.calls
    assert "session_member_usage AS (" in call.query
    assert "LEFT JOIN session_member_usage AS member_usage" in call.query


@pytest.mark.parametrize("metric_id", OTHER_METRICS)
def test_other_charts_keep_the_root_statement(metric_id):
    analytics = _Analytics()

    _read(analytics, metric_id)

    (call,) = analytics.calls
    assert "session_member_usage" not in call.query
    assert "member_ts_survivor_map" not in call.query


@pytest.mark.parametrize(
    ("metric_id", "aggregate"), [("cost", "avg"), ("total_cost", "sum")]
)
def test_a_bucket_with_an_unknown_session_cost_is_unknown(metric_id, aggregate):
    day = START.replace(hour=0, minute=0, second=0)
    analytics = _Analytics(
        rows=[
            {"time_bucket": day, "value": None, "primary_traffic": 2},
            {
                "time_bucket": day + timedelta(days=1),
                "value": 0.75,
                "primary_traffic": 1,
            },
        ]
    )

    result = _read(analytics, metric_id)

    (call,) = analytics.calls
    assert (
        "if(countIf(isNull(session_total_cost)) > 0, "
        f"CAST(NULL, 'Nullable(Float64)'), {aggregate}(session_total_cost)) AS value"
        in call.query
    )
    points = {point["timestamp"]: point for point in result["data"]}
    assert points[day.isoformat()]["value"] is None
    assert points[day.isoformat()]["primary_traffic"] == 2
    assert points[(day + timedelta(days=1)).isoformat()]["value"] == 0.75
    # A bucket with no session is still zero, not unknown.
    assert points[(day + timedelta(days=2)).isoformat()]["value"] == 0.0


def test_a_null_token_value_is_never_published_as_unknown():
    day = START.replace(hour=0, minute=0, second=0)
    analytics = _Analytics(
        rows=[{"time_bucket": day, "value": None, "primary_traffic": 1}]
    )

    result = _read(analytics, "total_tokens")

    points = {point["timestamp"]: point for point in result["data"]}
    assert points[day.isoformat()]["value"] == 0.0


# ---------------------------------------------------------------------------
# Bounds
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("metric_id", ["total_cost", "tokens"])
def test_the_member_statement_carries_a_row_cap_and_an_execution_cap(metric_id):
    analytics = _Analytics(caps=True)

    _read(analytics, metric_id)

    (call,) = analytics.calls
    assert call.caps["server_rows_to_read_cap"] == (
        graph.EXACT_GRAPH_SESSION_MEMBER_MAX_ROWS_TO_READ_DEFAULT
    )
    assert 0 < call.caps["server_execution_cap_ms"] <= (
        graph.EXACT_GRAPH_QUERY_TIMEOUT_MS
    )


def test_the_witness_and_fallback_statements_carry_the_caps_too():
    analytics = _Analytics(
        errors=[ServerException("witness", code=ErrorCodes.SET_SIZE_LIMIT_EXCEEDED)],
        caps=True,
    )

    _read(analytics, "total_cost", [_window(), _attribute()])

    witness, fallback = analytics.calls
    assert "session_scalar_witness_ids AS (" in witness.query
    assert "session_scalar_witness_ids AS (" not in fallback.query
    for call in (witness, fallback):
        assert "session_member_usage AS (" in call.query
        assert call.caps["server_rows_to_read_cap"] > 0
        assert call.caps["server_execution_cap_ms"] > 0
    assert witness.caps["server_execution_cap_ms"] <= (
        graph._SESSION_SCALAR_WITNESS_TIMEOUT_MS
    )


def test_a_statement_without_the_member_pass_sends_no_caps():
    analytics = _Analytics(caps=True)

    _read(analytics, "latency")

    (call,) = analytics.calls
    assert call.caps == {}


def test_an_executor_without_the_keywords_still_reads_the_member_sums():
    analytics = _StrictAnalytics()

    result = _read(analytics, "total_cost")

    (call,) = analytics.calls
    assert "session_member_usage AS (" in call.query
    assert result["query_complete"] is True


@pytest.mark.parametrize(
    "code",
    [ErrorCodes.TOO_MANY_ROWS, ErrorCodes.TOO_MANY_ROWS_OR_BYTES],
)
def test_a_row_cap_overflow_fails_the_refresh_instead_of_publishing(code):
    error = ServerException("Limit for rows to read exceeded", code=code)
    assert is_read_budget_error(error)
    analytics = _Analytics(errors=[error], caps=True)

    with pytest.raises(ServerException):
        _read(analytics, "total_cost")

    # With a witness, the unpruned retry is capped the same way and fails too.
    analytics = _Analytics(errors=[error, error], caps=True)
    with pytest.raises(ServerException):
        _read(analytics, "total_cost", [_window(), _attribute()])
    assert len(analytics.calls) == 2


@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        (5_000_000, 5_000_000),
        ("7000000", 7_000_000),
        (0, graph.EXACT_GRAPH_SESSION_MEMBER_MAX_ROWS_TO_READ_DEFAULT),
        (-1, graph.EXACT_GRAPH_SESSION_MEMBER_MAX_ROWS_TO_READ_DEFAULT),
        (10, graph.EXACT_GRAPH_SESSION_MEMBER_MAX_ROWS_TO_READ_DEFAULT),
        (10**12, graph.EXACT_GRAPH_SESSION_MEMBER_MAX_ROWS_TO_READ_DEFAULT),
        ("many", graph.EXACT_GRAPH_SESSION_MEMBER_MAX_ROWS_TO_READ_DEFAULT),
        (True, graph.EXACT_GRAPH_SESSION_MEMBER_MAX_ROWS_TO_READ_DEFAULT),
        (None, graph.EXACT_GRAPH_SESSION_MEMBER_MAX_ROWS_TO_READ_DEFAULT),
    ],
)
def test_the_row_cap_setting_is_bounded(configured, expected):
    with override_settings(EXACT_GRAPH_SESSION_MEMBER_MAX_ROWS_TO_READ=configured):
        assert graph._session_member_rows_to_read_cap() == expected


def test_the_row_cap_default_leaves_room_for_the_largest_recorded_window():
    # 207,479,677 physical rows in one valid twelve-month window; the member
    # statement reads the window several times.
    assert graph.EXACT_GRAPH_SESSION_MEMBER_MAX_ROWS_TO_READ_DEFAULT >= (
        8 * 207_479_677
    )


# ---------------------------------------------------------------------------
# Inline estimate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("member_rows", [False, True])
def test_the_inline_estimate_counts_members_when_the_member_pass_runs(member_rows):
    query, params = graph.session_graph_root_estimate_sql(
        project_id=PROJECT, filters=[_window()], member_rows=member_rows
    )
    compact = _compact(query)

    assert compact.startswith("EXPLAIN ESTIMATE SELECT trace_session_id FROM spans")
    assert ("parent_span_id = ''" in compact) is not member_rows
    for predicate in (
        "project_id = toUUID(%(project_id)s)",
        "is_deleted = 0",
        "start_time >= fromUnixTimestamp64Micro(%(start_date_us)s)",
        "start_time < fromUnixTimestamp64Micro(%(end_date_us)s)",
        "isNotNull(trace_session_id)",
    ):
        assert predicate in compact, predicate
    assert set(params) == {"project_id", "start_date_us", "end_date_us"}
