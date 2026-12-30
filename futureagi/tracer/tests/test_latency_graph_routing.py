"""Latency, monetary series and trace Traffic use qualified raw sources;
other metrics keep the fast unfiltered aggregate-state path.

The fast path reads ``spans``'s hourly aggregate states. They hold latency
only as t-digest states over every physically inserted row (no latency sum,
no version de-duplication), so they cannot publish the mean the filtered
path publishes. An unfiltered latency request therefore runs the filtered
path's own statement with an empty filter set - including its cost gate,
background hand-off, snapshot cache and pending envelope - so a chart with no
filter equals the same chart with a filter that matches everything. Graph
requests are per metric (``metric_id`` is part of the exact-snapshot
identity). Cost independently requires latest-live monetary flags, which the
hourly states cannot supply.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest import mock

import pytest

from tracer.services.clickhouse import graph_dispatch, session_graph

pytestmark = pytest.mark.unit

PROJECT_ID = "44444444-4444-4444-8444-444444444444"
ORG = "55555555-5555-4555-8555-555555555555"
WORKSPACE = "66666666-6666-4666-8666-666666666666"
WINDOW = {
    "column_id": "created_at",
    "filter_config": {
        "col_type": "SYSTEM_METRIC",
        "filter_type": "datetime",
        "filter_op": "between",
        "filter_value": ["2026-08-05T00:00:00Z", "2026-08-12T00:00:00Z"],
    },
}
ALWAYS_TRUE = {
    "column_id": "model",
    "filter_config": {
        "col_type": "SYSTEM_METRIC",
        "filter_type": "text",
        "filter_op": "equals",
        "filter_value": "gpt-4.1",
    },
}

# Every id the trace dispatcher publishes as the latency series.
LATENCY_IDS = ["latency", " Latency ", "", None, "unknown_metric"]
NON_LATENCY_IDS = [
    "tokens",
    "total_tokens",
    "prompt_tokens",
    "completion_tokens",
    "cost",
    "traffic",
    "error_rate",
]


class _RecordingAnalytics:
    """Answer every statement with an empty, correctly shaped graph result."""

    supports_per_query_read_settings = True

    def __init__(self, extra_columns: tuple[str, ...] = ()):
        self.statements: list[str] = []
        self._extra_columns = extra_columns

    def execute_ch_query(self, query, params=None, **_):
        self.statements.append(query)
        return SimpleNamespace(
            data=[],
            columns=sorted(
                graph_dispatch._TRACE_ROLLUP_RESULT_COLUMNS | set(self._extra_columns)
            ),
        )


@pytest.fixture(autouse=True)
def _affordable_reads(monkeypatch):
    """The cost probe answers "fits"; this module tests routes, not the gate."""

    from django.core.cache import cache

    cache.clear()
    monkeypatch.setattr(
        graph_dispatch, "estimate_raw_graph_scan_rows", lambda **_: 1_000
    )
    yield
    cache.clear()


def _trace_graph(metric_id, filters, *, observe_type="trace", analytics=None):
    analytics = analytics or _RecordingAnalytics()
    response = graph_dispatch.fetch_system_metric_graph_ch(
        analytics=analytics,
        project_id=PROJECT_ID,
        filters=filters,
        interval="day",
        metric_id=metric_id,
        observe_type=observe_type,
    )
    return response, analytics


def _is_hourly_state_statement(sql: str) -> bool:
    return "countMerge(n)" in sql and "latency_q" in sql


def _is_raw_span_statement(sql: str) -> bool:
    return "countMerge" not in sql and "FROM spans" in sql and "latency_ms" in sql


# ---------------------------------------------------------------------------
# Trace and span graphs: statement shapes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("observe_type", ["trace", "span"])
@pytest.mark.parametrize("metric_id", LATENCY_IDS)
def test_unfiltered_latency_runs_the_raw_span_statement(observe_type, metric_id):
    response, analytics = _trace_graph(metric_id, [WINDOW], observe_type=observe_type)

    assert response["query_status"] == "complete", response
    assert analytics.statements, "no statement ran"
    assert not any(_is_hourly_state_statement(sql) for sql in analytics.statements)
    graph_statements = [
        sql for sql in analytics.statements if _is_raw_span_statement(sql)
    ]
    assert len(graph_statements) == 1, analytics.statements
    # The filtered path's provenance, not the rollup's.
    assert response["query_provenance"] != "materialized_rollup"
    assert response["metric_statistic"] == "mean"


@pytest.mark.parametrize("observe_type", ["trace", "span"])
@pytest.mark.parametrize(
    ("metric_id", "output_column", "attribute_marker"),
    [
        (
            "time_to_first_token",
            "avg_time_to_first_token",
            "gen_ai.server.time_to_first_token",
        ),
        (
            "agent_talk_percentage",
            "avg_agent_talk_percentage",
            "call.talk_ratio",
        ),
    ],
)
def test_unfiltered_derived_attribute_metrics_run_the_raw_span_statement(
    observe_type, metric_id, output_column, attribute_marker
):
    analytics = _RecordingAnalytics(extra_columns=(output_column,))
    response, analytics = _trace_graph(
        metric_id, [WINDOW], observe_type=observe_type, analytics=analytics
    )

    assert response["query_status"] == "complete", response
    assert not any(_is_hourly_state_statement(sql) for sql in analytics.statements)
    graph_statements = [
        sql for sql in analytics.statements if _is_raw_span_statement(sql)
    ]
    assert len(graph_statements) == 1, analytics.statements
    assert f"AS {output_column}" in graph_statements[0]
    assert attribute_marker in graph_statements[0]
    assert response["query_provenance"] != "materialized_rollup"
    assert response["metric_statistic"] == "mean"


@pytest.mark.parametrize("observe_type", ["trace", "span"])
@pytest.mark.parametrize("metric_id", NON_LATENCY_IDS)
def test_unfiltered_metrics_use_their_qualified_source(observe_type, metric_id):
    response, analytics = _trace_graph(metric_id, [WINDOW], observe_type=observe_type)

    assert response["query_status"] == "complete", response
    if response["query_provenance"] == "materialized_rollup":
        # The hourly states count deleted spans, so that route first asks which
        # hours hold any.
        assert "is_deleted = 1" in analytics.statements.pop(0)
        if observe_type == "trace":
            # They hold no traces either: the bars are read beside them.
            assert "uniqExact(trace_id)" in analytics.statements.pop()
    assert len(analytics.statements) == 1
    if metric_id == "cost":
        assert _is_raw_span_statement(analytics.statements[0])
        assert "AS graph_monetary_spans" in analytics.statements[0]
        assert "AS graph_cost_flags" in analytics.statements[0]
        assert response["query_provenance"] == "bounded_candidates"
    elif metric_id == "traffic" and observe_type == "trace":
        sql = analytics.statements[0]
        assert "uniqExact(trace_id) AS traffic_count" in sql
        assert "parent_span_id IS NULL OR parent_span_id = ''" in sql
        assert "countMerge" not in sql
        assert response["query_provenance"] == "bounded_candidates"
    else:
        assert _is_hourly_state_statement(analytics.statements[0])
        assert response["query_provenance"] == "materialized_rollup"


@pytest.mark.parametrize("observe_type", ["trace", "span"])
def test_unfiltered_latency_is_the_always_true_filter_statement(observe_type):
    """The same statement shape as a filter that removes no row, minus the
    filter's own predicate: one raw span read, the same scalar source."""

    unfiltered, plain = _trace_graph("latency", [WINDOW], observe_type=observe_type)
    filtered, matched = _trace_graph(
        "latency", [WINDOW, ALWAYS_TRUE], observe_type=observe_type
    )
    assert unfiltered["query_status"] == filtered["query_status"] == "complete"
    assert unfiltered["query_provenance"] == filtered["query_provenance"]
    for statements in (plain.statements, matched.statements):
        assert [_is_raw_span_statement(sql) for sql in statements].count(True) == 1


@pytest.mark.parametrize("filters", [[], [WINDOW]], ids=["no-filters", "window"])
def test_unfiltered_latency_accepts_an_empty_filter_set(monkeypatch, filters):
    """No filter at all (the default 30-day window) is a valid exact read."""

    direct = mock.Mock(
        return_value={
            "metric_name": "latency",
            "data": [],
            "query_complete": True,
            "query_status": "complete",
            "query_sampled": False,
        }
    )
    rollup = mock.Mock()
    monkeypatch.setattr(graph_dispatch, "_fetch_direct_raw_system_metric_graph", direct)
    monkeypatch.setattr(graph_dispatch, "_fetch_rollup_system_metric_graph", rollup)

    response, _analytics = _trace_graph("latency", list(filters))

    rollup.assert_not_called()
    direct.assert_called_once()
    assert direct.call_args.kwargs["filters"] == filters
    assert direct.call_args.kwargs["metric_id"] == "latency"
    assert response["query_status"] == "complete"


@pytest.mark.parametrize("filters", [[], [WINDOW]], ids=["no-filters", "window"])
def test_trace_traffic_reads_only_root_projection_columns(filters):
    response, analytics = _trace_graph("traffic", list(filters))

    assert response["query_status"] == "complete"
    (sql,) = analytics.statements
    assert sql.count("FROM spans") == 1
    assert "uniqExact(trace_id) AS traffic_count" in sql
    assert "parent_span_id IS NULL OR parent_span_id = ''" in sql
    assert "start_time >= %(start_date)s" in sql
    assert "start_time < %(end_date)s" in sql
    assert "project_id = toUUID(%(project_id)s)" in sql
    assert "is_deleted = 0" in sql
    for unnecessary in ("attrs_string", "latency_ms", "_version", "FINAL", "JOIN"):
        assert unnecessary not in sql


def test_filtered_trace_traffic_reuses_root_contributions_without_an_extra_scan():
    response, analytics = _trace_graph("traffic", [WINDOW, ALWAYS_TRUE])

    assert response["query_status"] == "complete"
    (sql,) = analytics.statements
    assert sql.count("FROM spans") == 1
    assert "AS graph_contribution_match_0" in sql
    assert "parent_span_id IS NULL OR parent_span_id = ''" in sql
    assert "toUInt64(countIf(" in sql
    assert "> 0) AS graph_row_count" in sql
    assert "HAVING graph_match_0 = 1" in sql
    assert "(parent_span_id IS NULL OR parent_span_id = '') AND (1 = 1)" in sql
    assert "observation_type != ''" not in sql


def test_trace_traffic_cache_identity_carries_root_scope(monkeypatch):
    probes = []

    def pending(**call):
        probes.append(call)
        return {**call["pending_payload"], "query_refreshing": True}

    monkeypatch.setattr(graph_dispatch, "_read_or_refresh_exact_graph", pending)
    filters = [WINDOW, ALWAYS_TRUE]
    _trace_graph("traffic", filters)

    (call,) = probes
    scoped = call["identity"]["filters"]
    assert filters == [WINDOW, ALWAYS_TRUE], "caller filters must not be mutated"
    assert scoped[:2] == filters
    assert len(scoped) == 3
    assert scoped[-1]["_eval_task_trace_root"] is True
    assert scoped[-1]["filter_config"]["filter_op"] == "not_in"
    assert scoped[-1]["filter_config"]["filter_value"] == []


def test_trace_traffic_cost_probe_prices_root_projection_columns():
    from datetime import datetime

    from tracer.services.clickhouse.graph_read_cost import estimate_raw_graph_scan_rows

    analytics = mock.Mock()
    analytics.execute_ch_query.return_value = SimpleNamespace(
        data=[
            {
                "database": "default",
                "table": "spans",
                "parts": 1,
                "rows": 100,
                "marks": 1,
            }
        ],
        columns=["database", "table", "parts", "rows", "marks"],
    )
    rows = estimate_raw_graph_scan_rows(
        analytics=analytics,
        project_id=PROJECT_ID,
        scan_start=datetime(2026, 8, 5),
        scan_end=datetime(2026, 8, 12),
        timeout_ms=1_000,
        root_only=True,
    )

    assert rows == 100
    call = analytics.execute_ch_query.call_args
    sql = call.args[0]
    assert "SELECT trace_id, start_time" in sql
    assert "is_deleted = 0" in sql
    assert "parent_span_id IS NULL OR parent_span_id = ''" in sql
    assert call.kwargs["settings"]["optimize_use_projections"] == 1


def test_background_trace_traffic_without_saved_scope_counts_roots():
    analytics = _RecordingAnalytics()
    response = graph_dispatch.fetch_background_raw_system_metric_graph(
        analytics=analytics,
        project_id=PROJECT_ID,
        filters=[WINDOW],
        interval="day",
        metric_id="traffic",
        observe_type="trace",
    )

    assert response["query_status"] == "complete"
    (sql,) = analytics.statements
    assert "uniqExact(trace_id) AS traffic_count" in sql
    assert "parent_span_id IS NULL OR parent_span_id = ''" in sql


# ---------------------------------------------------------------------------
# Trace graph: the inline/background decision and the snapshot cache
# ---------------------------------------------------------------------------


def test_unfiltered_latency_too_big_for_the_wall_is_scheduled(monkeypatch):
    scheduled = []

    def schedule(**call):
        scheduled.append(call)
        return call["pending_payload"]

    monkeypatch.setattr(
        graph_dispatch,
        "_affordable_raw_graph_seed",
        lambda **_: graph_dispatch._GraphReadUnaffordable(estimated_rows=None),
    )
    monkeypatch.setattr(graph_dispatch, "_schedule_unaffordable_graph_read", schedule)
    rollup = mock.Mock()
    monkeypatch.setattr(graph_dispatch, "_fetch_rollup_system_metric_graph", rollup)

    response = graph_dispatch.fetch_system_metric_graph_ch(
        analytics=_RecordingAnalytics(),
        project_id=PROJECT_ID,
        filters=[WINDOW],
        interval="day",
        metric_id="latency",
        organization_id=ORG,
    )

    rollup.assert_not_called()
    (call,) = scheduled
    assert call["identity"]["filters"] == [WINDOW]
    assert call["identity"]["metric_id"] == "latency"
    assert call["identity"]["payload_version"] == (
        graph_dispatch.OBSERVE_SYSTEM_GRAPH_PAYLOAD_VERSION
    )
    assert response["query_status"] == "pending"
    assert response["metric_statistic"] == "mean"


def test_unfiltered_latency_serves_its_cached_snapshot(monkeypatch):
    cached = {
        "metric_name": "latency",
        "data": [{"timestamp": "2026-08-05T00:00:00", "value": 12.5}],
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
        "metric_statistic": "mean",
    }
    probes = []

    def read_or_refresh(**call):
        probes.append(call)
        return cached

    monkeypatch.setattr(graph_dispatch, "_read_or_refresh_exact_graph", read_or_refresh)
    analytics = _RecordingAnalytics()

    response = graph_dispatch.fetch_system_metric_graph_ch(
        analytics=analytics,
        project_id=PROJECT_ID,
        filters=[WINDOW],
        interval="day",
        metric_id="latency",
        organization_id=ORG,
    )

    assert analytics.statements == []
    assert probes[0]["namespace"] == "observe-system-graph"
    assert probes[0]["identity"]["filters"] == [WINDOW]
    assert response["data"] == cached["data"]


def test_unfiltered_latency_no_longer_needs_per_query_read_settings(monkeypatch):
    """The exact path runs with the filtered path's own contract; only the
    fast path needs per-query settings, and it still refuses without them."""

    direct = mock.Mock(
        return_value={
            "metric_name": "latency",
            "data": [],
            "query_complete": True,
            "query_status": "complete",
            "query_sampled": False,
        }
    )
    monkeypatch.setattr(graph_dispatch, "_fetch_direct_raw_system_metric_graph", direct)
    locked = _RecordingAnalytics()
    locked.supports_per_query_read_settings = False

    latency, _ = _trace_graph("latency", [WINDOW], analytics=locked)
    tokens, _ = _trace_graph("tokens", [WINDOW], analytics=locked)

    direct.assert_called_once()
    assert latency["query_status"] == "complete"
    assert tokens["query_status"] == "degraded"
    assert tokens["query_provenance"] == "server_read_policy_unavailable"


# ---------------------------------------------------------------------------
# Session graph
# ---------------------------------------------------------------------------


def _session_graph(metric_id, filters, monkeypatch):
    scheduled = []
    rollup = mock.Mock(
        return_value={
            "metric_name": metric_id,
            "data": [],
            "query_complete": True,
            "query_status": "complete",
            "query_sampled": False,
        }
    )

    def read_or_schedule(namespace, identity, **options):
        scheduled.append((namespace, identity))
        return options["pending_payload"]

    monkeypatch.setattr(session_graph, "_fetch_rollup_system_metric_graph", rollup)
    monkeypatch.setattr(
        session_graph, "read_or_schedule_exact_snapshot", read_or_schedule
    )
    response = session_graph.fetch_session_graph_ch(
        analytics=_RecordingAnalytics(),
        project_id=PROJECT_ID,
        filters=filters,
        interval="day",
        req_data_config={"type": "SYSTEM_METRIC", "id": metric_id},
        # As the view passes them: the request's organization and workspace.
        organization_id=ORG,
        workspace_id=WORKSPACE,
    )
    return response, rollup, scheduled


@pytest.mark.parametrize("filters", [[], [WINDOW]], ids=["no-filters", "window"])
def test_unfiltered_session_latency_schedules_the_exact_snapshot(monkeypatch, filters):
    response, rollup, scheduled = _session_graph("latency", filters, monkeypatch)

    rollup.assert_not_called()
    ((namespace, identity),) = scheduled
    assert namespace == "observe-session-system-graph"
    assert identity["filters"] == filters
    assert identity["metric_id"] == "latency"
    assert response["query_status"] == "pending"
    assert response["metric_statistic"] == "mean"


SESSION_ROLLUP_METRICS = ["avg_duration", "error_rate", "session_count", "traffic"]
SESSION_SUM_METRICS = [
    "completion_tokens",
    "cost",
    "input_tokens",
    "output_tokens",
    "prompt_tokens",
    "tokens",
    "total_cost",
    "total_tokens",
    "total_traces_count",
]


def test_session_rollup_allow_list_holds_only_delivery_invariant_metrics():
    assert session_graph._SESSION_ROLLUP_METRICS == frozenset(SESSION_ROLLUP_METRICS)
    assert session_graph._SESSION_ROLLUP_METRICS.isdisjoint(SESSION_SUM_METRICS)
    assert set(SESSION_SUM_METRICS) <= session_graph.SESSION_SYSTEM_METRICS


@pytest.mark.parametrize("metric_id", SESSION_ROLLUP_METRICS)
def test_unfiltered_delivery_invariant_session_metrics_keep_the_rollup(
    monkeypatch, metric_id
):
    response, rollup, scheduled = _session_graph(metric_id, [WINDOW], monkeypatch)

    rollup.assert_called_once()
    assert scheduled == []
    assert response["query_status"] == "complete"


@pytest.mark.parametrize("filters", [[], [WINDOW]], ids=["no-filters", "window"])
@pytest.mark.parametrize("metric_id", SESSION_SUM_METRICS)
def test_unfiltered_session_sum_metrics_schedule_the_exact_snapshot(
    monkeypatch, metric_id, filters
):
    response, rollup, scheduled = _session_graph(metric_id, filters, monkeypatch)

    rollup.assert_not_called()
    ((namespace, identity),) = scheduled
    assert namespace == "observe-session-system-graph"
    assert identity["filters"] == filters
    assert identity["metric_id"] == metric_id
    assert response["query_status"] == "pending"


def test_session_catalog_duration_reads_the_average_duration_series(monkeypatch):
    response, rollup, scheduled = _session_graph("duration", [WINDOW], monkeypatch)

    assert scheduled == []
    rollup.assert_called_once()
    assert rollup.call_args.kwargs["metric_id"] == "avg_duration"
    assert rollup.call_args.kwargs["filters"] == [WINDOW]
    assert response["metric_statistic"] == "mean"


# ---------------------------------------------------------------------------
# Users graph: it has no fast unfiltered path, so nothing moves
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("metric_id", ["latency", "active_users"])
def test_unfiltered_users_graph_reads_the_exact_statement(monkeypatch, metric_id):
    reads = []
    monkeypatch.setattr(graph_dispatch, "_affordable_user_graph_read", lambda **_: None)
    monkeypatch.setattr(
        graph_dispatch,
        "read_exact_user_system_graph",
        lambda **call: (
            reads.append(call)
            or {
                "metric_name": call["metric_id"],
                "data": [],
                "query_complete": True,
                "query_status": "complete",
                "query_sampled": False,
            }
        ),
    )
    graph_dispatch.fetch_user_system_metric_graph_ch(
        analytics=_RecordingAnalytics(),
        project_id=PROJECT_ID,
        filters=[WINDOW],
        interval="day",
        metric_id=metric_id,
    )
    ((call,),) = [reads]
    assert call["filters"] == [WINDOW]
