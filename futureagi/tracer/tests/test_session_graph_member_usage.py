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
from django.core.cache import cache
from django.test import override_settings

from tracer.services.trajectdb import exact_graph_reads as graph
from tracer.services.exact_aggregation_cache import (
    ExactRefreshBusy,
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

    def execute(self, query, params, *, timeout_ms, settings, **caps):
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
    def execute(self, query, params, *, timeout_ms, settings):
        return super().execute(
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


@pytest.mark.parametrize("metric_id", ["total_cost", "tokens"])
def test_the_direct_member_statement_carries_both_caps(metric_id):
    analytics = _Analytics(caps=True)

    _read(analytics, metric_id)

    (call,) = analytics.calls
    assert call.caps["server_rows_to_read_cap"] == 250_000_000
    # min(remaining wall ~180 s, member cap 60 s).
    assert call.caps["server_execution_cap_ms"] == 60_000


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
