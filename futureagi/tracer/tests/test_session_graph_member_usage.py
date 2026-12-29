"""Sessions cost and token charts sum every live member span, as the list does.

Roots still define a session's membership, window, latency, trace count and
error flags. Cost and token sums come from a member usage pass over the same
latest-version rows without the root predicate, reduced per (session, trace)
by the Sessions list's own reducer and joined onto the root aggregate by
session id. These are statement-shape, bound and single-flight contracts;
the live numbers are in ``test_session_graph_member_usage_ch25``.
"""

import re
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from clickhouse_driver.errors import ErrorCodes, ServerException
from django.conf import settings
from django.core.cache import cache
from django.test import override_settings
from django_redis.exceptions import ConnectionInterrupted
from redis.exceptions import RedisError

from tracer.services import exact_aggregation_cache
from tracer.services.clickhouse import exact_graph_reads as graph
from tracer.services.clickhouse.query_builders.trace_usage import usage_aggregate_sql
from tracer.services.clickhouse.read_budget import is_read_budget_error
from tracer.services.clickhouse.v2.query_builders.session_list import (
    SessionListQueryBuilderV2,
)
from tracer.services.exact_aggregation_cache import (
    ExactRefreshBusy,
    claim_single_flight_slot,
    release_single_flight_slot,
)

pytestmark = pytest.mark.unit
PROJECT = "22222222-2222-4222-8222-222222222222"
OTHER_PROJECT = "33333333-3333-4333-8333-333333333333"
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
    "total_traces_count",
)


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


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


# The member pass's own relation and alias names, matched as whole
# identifiers: the trace membership statement has its own, unrelated
# ``candidate_member_*`` names (``candidate_member_ts_survivor_map``, ...).
_MEMBER_PASS_MARKERS = (
    "member_physical_session_ids",
    "member_session_remap_candidate_array",
    "member_ts_survivor_map",
    "member_ts_remap",
    "session_member_usage_rows",
    "session_member_trace_usage",
    "session_member_usage",
    "member_usage_present",
)
_ROOT_USAGE_SUMS = (
    "sum(rs.total_tokens) AS session_total_tokens",
    "sum(rs.prompt_tokens) AS session_prompt_tokens",
    "sum(rs.completion_tokens) AS session_completion_tokens",
    "sum(rs.cost) AS session_total_cost",
)
_USAGE_FILTER_COLUMNS = {
    "total_cost": "session_total_cost",
    "total_tokens": "session_total_tokens",
}


def _assert_root_only(sql):
    for marker in _MEMBER_PASS_MARKERS:
        assert not re.search(rf"\b{marker}\b", sql), marker
    for root_sum in _ROOT_USAGE_SUMS:
        assert root_sum in sql, root_sum


def test_without_the_member_pass_usage_columns_are_root_span_sums():
    sql, _ = _source(member_usage=False)

    _assert_root_only(sql)


@pytest.mark.parametrize("column", ["total_cost", "total_tokens"])
def test_a_usage_filter_alone_never_turns_the_member_pass_on(column):
    sql, params = _source(
        [_window(), _system(column, "greater_than", 0)], member_usage=False
    )
    compact = _compact(sql)

    _assert_root_only(sql)
    # The filter is a HAVING on the root-span sum of the one grouped query.
    expected = _USAGE_FILTER_COLUMNS[column]
    assert (
        f"GROUP BY session_id HAVING session_start >= "
        f"fromUnixTimestamp64Micro(%(start_date_us)s) AND session_start < "
        f"fromUnixTimestamp64Micro(%(end_date_us)s) AND "
        f"{expected} > %(session_having_1)s" in compact
    )
    assert params["session_having_1"] == 0


@pytest.mark.parametrize("column", ["total_cost", "total_tokens"])
def test_with_the_member_pass_a_usage_filter_reads_member_sums(column):
    sql, params = _source([_window(), _system(column, "greater_than", 0)])
    compact = _compact(sql)

    assert "session_member_usage AS (" in sql
    expected = _USAGE_FILTER_COLUMNS[column]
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
        assert (
            "positionUTF8(lowerUTF8(toString(first_message)), "
            "lowerUTF8(toString(%(session_having_1)s))) > 0"
            in compact.rsplit("session_member_usage_rows_filtered WHERE", 1)[1]
        )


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
def test_one_predicate_decides_where_the_system_chart_runs_the_member_pass(
    metric_id, filters, expected
):
    assert (
        graph.session_system_graph_needs_member_usage(
            metric_id=metric_id, filters=filters
        )
        is expected
    )


# ---------------------------------------------------------------------------
# Membership for the Sessions eval and annotation charts stays root-only
# ---------------------------------------------------------------------------


def _membership_calls():
    """``_session_trace_membership_sql`` exactly as its callers build it."""

    return {
        # read_exact_eval_graph, session context.
        "eval": {
            "candidate_trace_ids_sql": graph._eval_partition_trace_ids_sql(),
        },
        # read_exact_annotation_graph, trace- and span-attached scores.
        "annotation-trace": {"candidate_trace_ids_param": "candidate_trace_ids"},
        "annotation-span": {
            "candidate_trace_ids_sql": graph._span_batch_trace_ids_sql(),
        },
    }


@pytest.mark.parametrize("caller", ["eval", "annotation-trace", "annotation-span"])
@pytest.mark.parametrize("column", ["total_cost", "total_tokens"])
def test_membership_with_a_usage_filter_never_carries_the_member_pass(
    monkeypatch, caller, column
):
    def refuse(**_kwargs):
        raise AssertionError("membership must not build the member usage pass")

    monkeypatch.setattr(graph, "_session_member_usage_sql", refuse)
    sql, params = graph._session_trace_membership_sql(
        project_id=PROJECT,
        filters=[_window(), _system(column, "greater_than", 1)],
        start_date=START,
        end_date=END,
        **_membership_calls()[caller],
    )
    compact = _compact(sql)

    _assert_root_only(sql)
    # The usage filter is a HAVING on the root-span sum, as before the member
    # pass existed: membership filters keep the root-span totals.
    expected = _USAGE_FILTER_COLUMNS[column]
    assert f"GROUP BY session_id HAVING {expected} > %(session_having_1)s" in compact
    assert params["session_having_1"] == 1
    assert len(re.findall(r"\bFROM\s+spans\s+FINAL\b", sql)) == len(
        re.findall(
            r"\bFROM\s+spans\s+FINAL\b",
            graph._session_trace_membership_sql(
                project_id=PROJECT,
                filters=[_window()],
                start_date=START,
                end_date=END,
                **_membership_calls()[caller],
            )[0],
        )
    )


def test_membership_source_equals_the_root_only_source():
    """The membership statement is the root-only source plus its selector."""

    filters = [_window(), _system("total_cost", "less_than", 10)]
    membership_sql, _ = graph._session_trace_membership_sql(
        project_id=PROJECT,
        filters=filters,
        start_date=START,
        end_date=END,
        candidate_trace_ids_param="candidate_trace_ids",
    )
    root_only, _ = graph._session_aggregate_source_sql(
        project_id=PROJECT,
        filters=filters,
        start_date=START,
        end_date=END,
        include_trace_ids=False,
        candidate_trace_ids_param="candidate_trace_ids",
    )

    assert root_only in membership_sql
    _assert_root_only(root_only)


def test_the_system_chart_with_a_usage_filter_keeps_the_member_pass_slot_and_caps(
    monkeypatch,
):
    claims = _recording_claims(monkeypatch)
    analytics = _Analytics(caps=True)

    _read(analytics, "latency", [_window(), _system("total_cost", "less_than", 10)])

    (call,) = analytics.calls
    assert "session_member_usage AS (" in call.query
    assert "sum(rs.cost) AS session_total_cost" not in call.query
    assert claims == [(_slot_key(), graph._session_member_slot_seconds())]
    assert call.caps["server_rows_to_read_cap"] == 250_000_000
    assert call.caps["server_execution_cap_ms"] == 60_000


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
    ("metric_id", "value"),
    [
        ("avg_traces_per_session", "avg(session_traces)"),
        ("total_traces_count", "sum(session_traces)"),
    ],
)
def test_trace_count_charts_aggregate_the_session_trace_counts(metric_id, value):
    analytics = _Analytics()

    _read(analytics, metric_id)

    (call,) = analytics.calls
    assert f"{value} AS value" in call.query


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
    points = {
        point["timestamp"].removesuffix("+00:00"): point for point in result["data"]
    }
    assert points[day.isoformat()]["value"] is None
    assert points[day.isoformat()]["primary_traffic"] == 2
    assert points[(day + timedelta(days=1)).isoformat()]["value"] == 0.75
    # A bucket with no session has a sum, 0, and no average.
    empty = points[(day + timedelta(days=2)).isoformat()]
    assert empty["value"] == (None if aggregate == "avg" else 0.0)
    assert empty["primary_traffic"] == 0


def test_a_null_token_value_is_never_published_as_unknown():
    day = START.replace(hour=0, minute=0, second=0)
    analytics = _Analytics(
        rows=[{"time_bucket": day, "value": None, "primary_traffic": 1}]
    )

    result = _read(analytics, "total_tokens")

    points = {
        point["timestamp"].removesuffix("+00:00"): point for point in result["data"]
    }
    assert points[day.isoformat()]["value"] == 0.0


# ---------------------------------------------------------------------------
# Bounds
# ---------------------------------------------------------------------------


def _witness_then_fallback():
    return _Analytics(
        errors=[ServerException("witness", code=ErrorCodes.SET_SIZE_LIMIT_EXCEEDED)],
        caps=True,
    )


def test_the_registered_member_bounds_have_the_reviewed_defaults():
    assert settings.EXACT_GRAPH_SESSION_MEMBER_MAX_ROWS_TO_READ == 250_000_000
    assert settings.EXACT_GRAPH_SESSION_MEMBER_MAX_EXECUTION_MS == 60_000
    assert settings.EXACT_GRAPH_SESSION_MEMBER_MAX_EXECUTION_MS < (
        settings.GRAPH_BACKGROUND_WALL_MS
    )
    assert graph._session_member_rows_to_read_cap() == 250_000_000
    assert graph._session_member_execution_cap_ms() == 60_000
    # One full read of the largest valid window on record fits.
    assert 207_479_677 <= graph._session_member_rows_to_read_cap()


@pytest.mark.parametrize("metric_id", ["total_cost", "tokens"])
def test_the_direct_member_statement_carries_both_caps(metric_id):
    analytics = _Analytics(caps=True)

    _read(analytics, metric_id)

    (call,) = analytics.calls
    assert call.caps["server_rows_to_read_cap"] == 250_000_000
    # min(remaining wall ~180 s, member cap 60 s).
    assert call.caps["server_execution_cap_ms"] == 60_000


def test_the_witness_and_fallback_statements_carry_both_caps():
    analytics = _witness_then_fallback()

    _read(analytics, "total_cost", [_window(), _attribute()])

    witness, fallback = analytics.calls
    assert "session_scalar_witness_ids AS (" in witness.query
    assert "session_scalar_witness_ids AS (" not in fallback.query
    for call in (witness, fallback):
        assert "session_member_usage AS (" in call.query
        assert call.caps["server_rows_to_read_cap"] == 250_000_000
    # The witness keeps its own, tighter statement ceiling.
    assert witness.caps["server_execution_cap_ms"] == (
        graph._SESSION_SCALAR_WITNESS_TIMEOUT_MS
    )
    assert fallback.caps["server_execution_cap_ms"] == 60_000


def test_a_lower_member_cap_binds_every_member_statement():
    with override_settings(EXACT_GRAPH_SESSION_MEMBER_MAX_EXECUTION_MS=1_500):
        direct = _Analytics(caps=True)
        _read(direct, "total_cost")
        staged = _witness_then_fallback()
        _read(staged, "total_cost", [_window(), _attribute()])

    assert direct.calls[0].caps["server_execution_cap_ms"] == 1_500
    witness, fallback = staged.calls
    assert witness.caps["server_execution_cap_ms"] == 1_500
    assert fallback.caps["server_execution_cap_ms"] == 1_500


def test_a_shorter_remaining_wall_binds_every_member_statement(monkeypatch):
    # min(remaining wall, cap): with 20 s of wall left, no statement asks
    # for the 60 s member cap.
    monkeypatch.setattr(graph, "EXACT_GRAPH_QUERY_TIMEOUT_MS", 20_000)
    direct = _Analytics(caps=True)
    _read(direct, "total_cost")
    staged = _witness_then_fallback()
    _read(staged, "total_cost", [_window(), _attribute()])

    cap = direct.calls[0].caps["server_execution_cap_ms"]
    assert 15_000 < cap <= 20_000
    witness, fallback = staged.calls
    assert witness.caps["server_execution_cap_ms"] == (
        graph._SESSION_SCALAR_WITNESS_TIMEOUT_MS
    )
    assert 15_000 < fallback.caps["server_execution_cap_ms"] <= 20_000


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


def test_the_row_cap_follows_its_registered_setting():
    with override_settings(EXACT_GRAPH_SESSION_MEMBER_MAX_ROWS_TO_READ=5_000_000):
        analytics = _Analytics(caps=True)
        _read(analytics, "total_cost")

    assert analytics.calls[0].caps["server_rows_to_read_cap"] == 5_000_000


# ---------------------------------------------------------------------------
# Single flight per project and window
# ---------------------------------------------------------------------------


def _slot_key(project_id=PROJECT, start=START, end=END):
    return graph._session_member_slot_key(
        project_id=project_id, start_date=start, end_date=end
    )


def _recording_claims(monkeypatch):
    claims = []
    original = graph.claim_single_flight_slot

    def claim(key, *, timeout_seconds):
        claims.append((key, timeout_seconds))
        return original(key, timeout_seconds=timeout_seconds)

    monkeypatch.setattr(graph, "claim_single_flight_slot", claim)
    return claims


def test_the_slot_key_covers_project_and_window_only(monkeypatch):
    claims = _recording_claims(monkeypatch)

    _read(_Analytics(), "total_cost")
    _read(_Analytics(), "prompt_tokens", [_window(), _attribute()])
    _read(
        _Analytics(),
        "latency",
        [_window(), _system("total_tokens", "greater_than", 1)],
    )

    # Three charts, metrics and filters differ: one slot.
    assert len(claims) == 3
    assert {key for key, _timeout in claims} == {_slot_key()}
    key = _slot_key()
    # A digest only: the key is the prefix plus a sha256 hex digest, so no
    # project id or window bound is stored in it.
    digest = key.removeprefix(graph._SESSION_MEMBER_SLOT_PREFIX)
    assert key.startswith(graph._SESSION_MEMBER_SLOT_PREFIX)
    assert re.fullmatch(r"[0-9a-f]{64}", digest)
    assert PROJECT not in key
    assert _slot_key(project_id=OTHER_PROJECT) != key
    assert _slot_key(start=START + timedelta(microseconds=1)) != key
    assert _slot_key(end=END + timedelta(microseconds=1)) != key


@pytest.mark.parametrize("metric_id", OTHER_METRICS)
def test_charts_without_the_member_pass_take_no_slot(monkeypatch, metric_id):
    claims = _recording_claims(monkeypatch)
    held = claim_single_flight_slot(_slot_key(), timeout_seconds=60)

    _read(_Analytics(), metric_id)

    assert claims == []
    assert cache.get(_slot_key()) == held


def test_a_held_slot_stops_a_second_member_pass():
    held = claim_single_flight_slot(_slot_key(), timeout_seconds=60)
    analytics = _Analytics(caps=True)

    with pytest.raises(ExactRefreshBusy):
        _read(analytics, "total_cost")
    with pytest.raises(ExactRefreshBusy):
        _read(analytics, "tokens", [_window(), _attribute()])

    # No statement was sent and the holder still owns its slot.
    assert analytics.calls == []
    assert cache.get(_slot_key()) == held
    # Another window of the same project is a different slot.
    other = _Analytics()
    graph.read_exact_session_system_graph(
        analytics=other,
        project_id=PROJECT,
        filters=[
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [START, END + timedelta(hours=1)],
                },
            }
        ],
        interval="day",
        metric_id="total_cost",
    )
    assert len(other.calls) == 1


def test_the_slot_is_released_on_success():
    _read(_Analytics(caps=True), "total_cost")

    assert cache.get(_slot_key()) is None


@pytest.mark.parametrize(
    "error",
    [
        ServerException("syntax", code=ErrorCodes.SYNTAX_ERROR),
        ServerException("stopped", code=ErrorCodes.TIMEOUT_EXCEEDED),
        ServerException("rows", code=ErrorCodes.TOO_MANY_ROWS),
    ],
    ids=["error", "timeout", "row-cap"],
)
def test_the_slot_is_released_on_error_and_timeout(error):
    with pytest.raises(ServerException):
        _read(_Analytics(errors=[error], caps=True), "total_cost")
    assert cache.get(_slot_key()) is None

    # Witness then fallback: both fail, the slot is still released.
    staged = _Analytics(errors=[error, error], caps=True)
    with pytest.raises(ServerException):
        _read(staged, "total_cost", [_window(), _attribute()])
    assert cache.get(_slot_key()) is None


def test_the_witness_and_fallback_each_hold_the_slot():
    seen = []

    class _Probe(_Analytics):
        def execute_ch_query(self, query, params, **options):
            seen.append(cache.get(_slot_key()))
            return super().execute_ch_query(query, params, **options)

    staged = _Probe(
        errors=[ServerException("witness", code=ErrorCodes.SET_SIZE_LIMIT_EXCEEDED)],
        caps=True,
    )
    _read(staged, "total_cost", [_window(), _attribute()])

    assert len(seen) == 2 and all(seen)
    # Each statement took its own token.
    assert seen[0] != seen[1]
    assert cache.get(_slot_key()) is None


def test_a_stale_token_does_not_release_another_holders_slot():
    key = _slot_key()
    first = claim_single_flight_slot(key, timeout_seconds=60)
    assert claim_single_flight_slot(key, timeout_seconds=60) is None

    # The first holder's slot expired and another read took it.
    cache.delete(key)
    second = claim_single_flight_slot(key, timeout_seconds=60)
    assert second and second != first

    assert release_single_flight_slot(key, first) is False
    assert release_single_flight_slot(key, "") is False
    assert cache.get(key) == second
    assert release_single_flight_slot(key, second) is True
    assert cache.get(key) is None


@pytest.mark.parametrize(
    ("execution_ms", "expected_seconds"),
    [(60_000, 90), (1_500, 32), (120_000, 150)],
)
def test_the_slot_lives_for_the_execution_cap_plus_a_margin(
    monkeypatch, execution_ms, expected_seconds
):
    adds = []

    class _Cache:
        def add(self, key, value, timeout):
            adds.append((key, timeout))
            return True

    monkeypatch.setattr(exact_aggregation_cache, "cache", _Cache())
    monkeypatch.setattr(graph, "release_single_flight_slot", lambda *_args: True)

    with override_settings(EXACT_GRAPH_SESSION_MEMBER_MAX_EXECUTION_MS=execution_ms):
        assert graph._session_member_slot_seconds() == expected_seconds
        _read(_Analytics(), "total_cost")

    assert adds == [(_slot_key(), expected_seconds)]
    assert expected_seconds == -(-execution_ms // 1000) + (
        graph._SESSION_MEMBER_SLOT_MARGIN_SECONDS
    )


@pytest.mark.parametrize(
    "error",
    [
        ConnectionInterrupted(connection=None),
        RedisError("down"),
        OSError("down"),
    ],
    ids=["django-redis", "redis", "socket"],
)
def test_a_cache_outage_on_release_is_logged_not_raised(monkeypatch, error):
    class _Cache:
        def get(self, key):
            raise error

    monkeypatch.setattr(exact_aggregation_cache, "cache", _Cache())

    assert release_single_flight_slot(_slot_key(), "token") is False


def test_a_programming_error_on_release_is_not_hidden(monkeypatch):
    class _Cache:
        def get(self, key):
            raise TypeError("bug")

    monkeypatch.setattr(exact_aggregation_cache, "cache", _Cache())

    with pytest.raises(TypeError):
        release_single_flight_slot(_slot_key(), "token")


@pytest.mark.parametrize("timeout", [0, -1, 1.5, True])
def test_a_slot_timeout_must_be_a_positive_int(timeout):
    with pytest.raises(ValueError, match="timeout"):
        claim_single_flight_slot(_slot_key(), timeout_seconds=timeout)


# ---------------------------------------------------------------------------
# Worker outcome of a busy slot
# ---------------------------------------------------------------------------


def _run_worker(monkeypatch, outcome, *, start="started"):
    from tracer.tasks import exact_aggregation

    finished, published = [], []
    # The worker first promotes and admits its claim; "started" reaches the
    # read, "deferred" and anything else return before it.
    monkeypatch.setattr(exact_aggregation, "start_exact_refresh", lambda *_: start)
    # The lease-renewal thread renews through this between reads.
    monkeypatch.setattr(exact_aggregation, "activate_exact_refresh", lambda *_: True)
    monkeypatch.setattr(exact_aggregation, "refresh_claim_is_current", lambda *_: True)
    monkeypatch.setattr(
        exact_aggregation,
        "publish_exact_snapshot_for_refresh",
        lambda *args: published.append(args) or {"published": True},
    )
    monkeypatch.setattr(
        exact_aggregation,
        "finish_exact_refresh",
        lambda *args, succeeded: finished.append(succeeded),
    )

    def load(_namespace, _identity):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(exact_aggregation, "_load_exact_payload", load)
    worker = exact_aggregation.refresh_exact_aggregation_snapshot._original_func
    return worker, finished, published


def test_a_busy_slot_leaves_the_refresh_pending_not_failed(monkeypatch):
    worker, finished, published = _run_worker(
        monkeypatch, ExactRefreshBusy("session member usage read already running")
    )

    # No exception: the workflow does not fail.
    worker(
        namespace="observe-session-system-graph",
        identity={"project_id": PROJECT},
        refresh_token="token",
    )

    assert published == []
    # Released like a deferred admission: no failed state is recorded.
    assert finished == [True]


def test_a_real_failure_still_fails_the_refresh(monkeypatch):
    worker, finished, published = _run_worker(
        monkeypatch, ServerException("rows", code=ErrorCodes.TOO_MANY_ROWS)
    )

    with pytest.raises(RuntimeError, match="exact aggregation refresh failed"):
        worker(
            namespace="observe-session-system-graph",
            identity={"project_id": PROJECT},
            refresh_token="token",
        )

    assert published == []
    assert finished == [False]


def test_a_successful_read_publishes_and_finishes_succeeded(monkeypatch):
    worker, finished, published = _run_worker(monkeypatch, {"data": []})

    worker(
        namespace="observe-session-system-graph",
        identity={"project_id": PROJECT},
        refresh_token="token",
    )

    assert len(published) == 1
    assert finished == [True]


@pytest.mark.parametrize(
    ("start", "expected"),
    [("deferred", [True]), ("not_current", [False]), ("error", [False])],
)
def test_an_unstarted_refresh_never_reads(monkeypatch, start, expected):
    # Busy and deferred both release without a failed state; a claim that is
    # not current or failed to start keeps the existing failed path.
    worker, finished, published = _run_worker(
        monkeypatch, AssertionError("must not read"), start=start
    )

    worker(
        namespace="observe-session-system-graph",
        identity={"project_id": PROJECT},
        refresh_token="token",
    )

    assert published == []
    assert finished == expected


def test_busy_retry_backoff_grows_caps_and_defers_reschedule(monkeypatch):
    from django.core.cache import cache

    from tracer.services import exact_aggregation_cache as cache_mod

    cache.clear()
    now = [1000.0]
    monkeypatch.setattr(cache_mod.time, "time", lambda: now[0])
    namespace = "observe-session-system-graph"
    identity = {"project_id": PROJECT, "metric_id": "total_cost"}

    delays = [
        cache_mod.record_exact_refresh_busy(namespace, identity) for _ in range(6)
    ]
    assert delays == [5, 10, 20, 40, 60, 60]

    # While cooling down, polls stay pending/running without enqueueing a workflow.
    enqueued = []
    monkeypatch.setattr(
        cache_mod, "_configured_exact_aggregation_task_queue", lambda: "exact"
    )
    monkeypatch.setattr(cache_mod, "exact_refresh_workers_ready", lambda _ns: True)
    monkeypatch.setattr(
        cache_mod,
        "_enqueue_exact_refresh",
        lambda *args: enqueued.append(args) or True,
    )

    cooling = cache_mod.read_or_schedule_exact_snapshot(
        namespace,
        identity,
        refresh=False,
        pending_payload={"data": []},
    )
    assert cooling["query_refreshing"] is True
    assert enqueued == []

    # Once the backoff window elapses, the next poll schedules a refresh again.
    now[0] += 61.0
    resumed = cache_mod.read_or_schedule_exact_snapshot(
        namespace,
        identity,
        refresh=False,
        pending_payload={"data": []},
    )
    assert resumed["query_refreshing"] is True
    assert len(enqueued) == 1
    cache.clear()


def test_busy_retry_backoff_resets_after_publish(monkeypatch):
    from django.core.cache import cache

    from tracer.services import exact_aggregation_cache as cache_mod

    cache.clear()
    namespace = "observe-session-system-graph"
    identity = {"project_id": PROJECT, "metric_id": "total_tokens"}

    assert cache_mod.record_exact_refresh_busy(namespace, identity) == 5
    assert cache_mod.record_exact_refresh_busy(namespace, identity) == 10

    monkeypatch.setattr(cache_mod, "_publish_fenced_snapshot", lambda *_a: True)
    published = cache_mod.publish_exact_snapshot_for_refresh(
        namespace,
        identity,
        {
            "data": [],
            "query_complete": True,
            "query_status": "complete",
            "query_sampled": False,
        },
        "token-1",
    )
    assert published is not None
    assert cache_mod.record_exact_refresh_busy(namespace, identity) == 5
    cache.clear()


def test_busy_worker_records_backoff_interval(monkeypatch):
    from tracer.tasks import exact_aggregation

    recorded = []
    monkeypatch.setattr(
        exact_aggregation,
        "record_exact_refresh_busy",
        lambda ns, ident: recorded.append((ns, ident)) or 5,
    )
    worker, finished, published = _run_worker(
        monkeypatch, ExactRefreshBusy("session member usage read already running")
    )

    worker(
        namespace="observe-session-system-graph",
        identity={"project_id": PROJECT},
        refresh_token="token",
    )

    assert recorded == [("observe-session-system-graph", {"project_id": PROJECT})]
    assert published == []
    assert finished == [True]
