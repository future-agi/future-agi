"""The session rollup graph reads only the states the requested metric needs."""

from __future__ import annotations

import re
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from tracer.services.clickhouse import session_graph
from tracer.services.clickhouse.query_builders.session_time_series import (
    SessionRollupTimeSeriesQueryBuilder,
)
from tracer.services.clickhouse.read_budget import ReadDeadline

pytestmark = pytest.mark.unit

PROJECT_ID = "11111111-1111-4111-8111-111111111111"

WINDOW_FILTERS = [
    {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": ["2026-06-15T00:00:00Z", "2026-09-15T00:00:00Z"],
        },
    }
]

# metric_id -> (merge functions the statement may call, projected metric column)
EXPECTED_PROJECTION: dict[str, tuple[set[str], str]] = {
    "traffic": ({"minMerge"}, "traffic_count"),
    "session_count": ({"minMerge"}, "session_count"),
    "error_rate": ({"minMerge", "countIfMerge"}, "error_rate"),
    "avg_duration": ({"minMerge", "maxMerge"}, "avg_duration"),
    "latency": ({"minMerge", "quantilesTDigestMerge"}, "avg_latency"),
}

# Cost and token metrics: the rollup's sum states count every delivery of a
# span, so the rollup builder must refuse them.
SUM_METRICS = (
    "completion_tokens",
    "cost",
    "input_tokens",
    "output_tokens",
    "prompt_tokens",
    "tokens",
    "total_cost",
    "total_tokens",
)


def _build(metric_id: str) -> str:
    builder = SessionRollupTimeSeriesQueryBuilder(
        project_id=PROJECT_ID,
        filters=WINDOW_FILTERS,
        interval="day",
        metric_id=metric_id,
    )
    query, _params = builder.build()
    return query


def _merge_calls(query: str) -> set[str]:
    return set(re.findall(r"\b(\w+Merge)\s*\(", query))


@pytest.mark.parametrize("metric_id", sorted(EXPECTED_PROJECTION))
def test_rollup_merges_only_the_states_the_metric_needs(metric_id):
    expected_merges, metric_column = EXPECTED_PROJECTION[metric_id]

    query = _build(metric_id)

    assert _merge_calls(query) == expected_merges
    # The session key and its start are structural: the outer window predicate
    # binds session_start, so minMerge(first_seen) is always read.
    assert "minMerge(sps.first_seen) AS session_start" in query
    assert "count() AS traffic_count" in query
    assert f"AS {metric_column}" in query


@pytest.mark.parametrize("metric_id", sorted(set(EXPECTED_PROJECTION) - {"latency"}))
def test_only_latency_pays_for_the_per_session_tdigest(metric_id):
    assert "quantilesTDigestMerge" not in _build(metric_id)
    assert "sps.latency_q" not in _build(metric_id)


@pytest.mark.parametrize(
    ("metric_id", "state"),
    [
        ("error_rate", "countIfMerge(sps.error_count) AS session_error_count"),
        ("avg_duration", "maxMerge(sps.last_seen) AS session_end"),
    ],
)
def test_metric_reads_its_own_state_column(metric_id, state):
    assert state in _build(metric_id)


@pytest.mark.parametrize("metric_id", sorted(EXPECTED_PROJECTION))
def test_no_answerable_metric_reads_a_sum_state(metric_id):
    assert "sumMerge" not in _build(metric_id)


def test_traffic_projects_two_columns_only():
    query = _build("traffic")

    outer_select = query.split("FROM (")[0]
    assert outer_select.count(" AS ") == 2
    assert "avg_traces_per_session" not in query
    assert "CAST(NULL" not in query


def test_every_rollup_metric_is_answerable():
    for metric_id in session_graph._SESSION_ROLLUP_METRICS:
        assert metric_id in EXPECTED_PROJECTION


def test_unsupported_metric_is_rejected():
    with pytest.raises(ValueError, match="cannot answer"):
        SessionRollupTimeSeriesQueryBuilder(
            project_id=PROJECT_ID,
            filters=WINDOW_FILTERS,
            metric_id="avg_traces_per_session",
        )


@pytest.mark.parametrize("metric_id", SUM_METRICS)
def test_sum_metric_is_rejected(metric_id):
    with pytest.raises(ValueError, match="cannot answer"):
        SessionRollupTimeSeriesQueryBuilder(
            project_id=PROJECT_ID,
            filters=WINDOW_FILTERS,
            metric_id=metric_id,
        )


def test_no_sum_metric_is_routed_to_the_rollup():
    assert session_graph._SESSION_ROLLUP_METRICS.isdisjoint(SUM_METRICS)


def test_result_columns_describe_the_projected_statement():
    builder = SessionRollupTimeSeriesQueryBuilder(
        project_id=PROJECT_ID,
        filters=WINDOW_FILTERS,
        metric_id="error_rate",
    )

    assert builder.result_columns == frozenset(
        {"time_bucket", "traffic_count", "error_rate"}
    )


def test_format_result_defaults_the_columns_the_statement_did_not_compute():
    builder = SessionRollupTimeSeriesQueryBuilder(
        project_id=PROJECT_ID,
        filters=WINDOW_FILTERS,
        interval="day",
        metric_id="error_rate",
    )
    builder.build()
    rows = [
        {
            "time_bucket": datetime(2026, 6, 15),
            "traffic_count": 7,
            "error_rate": 1.5,
        }
    ]

    formatted = builder.format_result(
        rows, ["time_bucket", "traffic_count", "error_rate"]
    )

    assert set(formatted) == {
        "latency",
        "tokens",
        "cost",
        "traffic",
        "prompt_tokens",
        "completion_tokens",
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "error_rate",
        "session_count",
        "avg_duration",
        "avg_traces_per_session",
        "total_cost",
    }
    assert formatted["error_rate"][0]["value"] == 1.5
    assert formatted["traffic"][0]["traffic"] == 7
    # Absent keys must read as zero rather than raising or shifting a column.
    assert formatted["latency"][0]["value"] == 0
    assert formatted["cost"][0]["value"] == 0
    assert formatted["session_count"][0]["value"] == 0


class _RecordingAnalytics:
    """Capture the statement and the per-query settings the dispatcher sends."""

    supports_server_rows_to_read_cap = True

    def __init__(
        self,
        rows: list[dict[str, Any]],
        columns: list[str],
        *,
        responses: list[Any] | None = None,
        on_call=None,
    ) -> None:
        self.rows = rows
        self.columns = columns
        self._responses = list(responses) if responses is not None else None
        self._on_call = on_call
        self.calls: list[dict[str, Any]] = []

    def execute_ch_query(
        self,
        query,
        params=None,
        timeout_ms=None,
        settings=None,
        *,
        server_execution_cap_ms=None,
        server_rows_to_read_cap=None,
    ):
        call = {
            "query": query,
            "params": params,
            "timeout_ms": timeout_ms,
            "settings": settings,
            "server_execution_cap_ms": server_execution_cap_ms,
            "server_rows_to_read_cap": server_rows_to_read_cap,
        }
        self.calls.append(call)
        if self._on_call is not None:
            self._on_call(call)
        if self._responses is not None and self._responses:
            nxt = self._responses.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt
        return SimpleNamespace(data=self.rows, columns=self.columns)


def _fetch(metric_id: str, rows, columns):
    analytics = _RecordingAnalytics(rows, columns)
    # Go through the dispatcher's own wrapper: it is what merges the phase
    # settings against the read caps before they reach ClickHouse.
    bounded = session_graph._DeadlineBoundAnalytics(
        analytics,
        ReadDeadline.start(60_000),
    )
    response = session_graph._fetch_rollup_system_metric_graph(
        analytics=bounded,
        project_id=PROJECT_ID,
        filters=WINDOW_FILTERS,
        interval="day",
        metric_id=metric_id,
        started=0.0,
    )
    return analytics, response


def test_dispatch_asks_for_the_requested_metric_and_aggregates_in_order():
    rows = [
        {"time_bucket": datetime(2026, 6, 15), "traffic_count": 3, "error_rate": 2.0}
    ]

    analytics, response = _fetch(
        "error_rate", rows, ["time_bucket", "traffic_count", "error_rate"]
    )

    call = analytics.calls[0]
    assert call["settings"]["optimize_aggregation_in_order"] == 1
    assert call["settings"]["max_threads"] == 4
    assert "quantilesTDigestMerge" not in call["query"]
    assert "sumMerge" not in call["query"]
    assert "countIfMerge(sps.error_count)" in call["query"]
    assert response["metric_name"] == "error_rate"
    assert response["data"][0]["value"] == 2.0
    assert response["data"][0]["primary_traffic"] == 3
    assert response["query_provenance"] == "materialized_rollup"
    assert response["query_exact"] is False


@pytest.mark.parametrize(
    ("metric_id", "column", "value"),
    [
        ("traffic", "traffic_count", 4),
        ("session_count", "session_count", 4),
        ("avg_duration", "avg_duration", 12.0),
    ],
)
def test_dispatch_reads_the_column_the_statement_projected(metric_id, column, value):
    """The metrics with no _SYSTEM_METRIC_FIELDS entry read their own key."""

    row = {"time_bucket": datetime(2026, 6, 15), "traffic_count": 4}
    row[column] = value

    _analytics, response = _fetch(metric_id, [row], list(row))

    assert response["data"][0]["value"] == value
    assert response["data"][0]["primary_traffic"] == 4


@pytest.mark.parametrize(
    ("metric_id", "of_nothing"),
    [("avg_duration", None), ("error_rate", None), ("session_count", 0)],
)
def test_a_day_without_a_session_has_a_count_but_no_average(metric_id, of_nothing):
    row = {"time_bucket": datetime(2026, 6, 15), "traffic_count": 4, metric_id: 3}

    _analytics, response = _fetch(metric_id, [row], list(row))

    values = {point["timestamp"][:10]: point["value"] for point in response["data"]}
    assert values.pop("2026-06-15") == 3
    assert values and set(values.values()) == {of_nothing}


DELETED_A = "22222222-2222-4222-8222-222222222222"
DELETED_B = "33333333-3333-4333-8333-333333333333"


@pytest.mark.parametrize("metric_id", sorted(EXPECTED_PROJECTION))
def test_no_deleted_session_leaves_the_statement_unchanged(metric_id):
    plain = SessionRollupTimeSeriesQueryBuilder(
        project_id=PROJECT_ID, filters=WINDOW_FILTERS, metric_id=metric_id
    )
    empty = SessionRollupTimeSeriesQueryBuilder(
        project_id=PROJECT_ID,
        filters=WINDOW_FILTERS,
        metric_id=metric_id,
        excluded_session_ids=[],
    )
    plain_query, plain_params = plain.build()
    empty_query, empty_params = empty.build()

    assert empty_query == plain_query
    assert empty_params == plain_params
    assert "excluded_session_ids" not in plain_params
    assert "NOT IN" not in plain_query


@pytest.mark.parametrize("metric_id", sorted(EXPECTED_PROJECTION))
def test_deleted_sessions_are_left_out_of_the_session_source(metric_id):
    builder = SessionRollupTimeSeriesQueryBuilder(
        project_id=PROJECT_ID,
        filters=WINDOW_FILTERS,
        metric_id=metric_id,
        excluded_session_ids=[DELETED_A, DELETED_B, DELETED_A, ""],
    )
    query, params = builder.build()

    predicate = "WHERE sps.trace_session_id NOT IN %(excluded_session_ids)s"
    assert query.count(predicate) == 1
    # Before the per-session GROUP BY, after the sort-key PREWHERE.
    assert (
        query.index("PREWHERE sps.project_id")
        < query.index(predicate)
        < query.index("GROUP BY session_id")
    )
    # Bound, de-duplicated, never inlined by the builder.
    assert params["excluded_session_ids"] == (DELETED_A, DELETED_B)
    assert DELETED_A not in query


def test_dispatch_sends_the_projects_deleted_sessions_to_the_rollup(monkeypatch):
    from tracer.services.attachments import session_deletion

    asked = []
    tombstoned_id = "tombstoned-session-1"

    def deleted(project_id):
        asked.append(project_id)
        return [DELETED_A, tombstoned_id]

    monkeypatch.setattr(session_deletion, "recent_deleted_overlay_session_ids", deleted)
    monkeypatch.setattr(
        session_deletion, "recent_deleted_pg_session_ids", lambda _pid: []
    )
    analytics = _RecordingAnalytics(
        [],
        [],
        responses=[
            SimpleNamespace(
                data=[{"session_id": tombstoned_id}], columns=["session_id"]
            ),
            SimpleNamespace(
                data=[{"session_id": tombstoned_id}], columns=["session_id"]
            ),
            SimpleNamespace(
                data=[{"time_bucket": datetime(2026, 6, 15), "traffic_count": 2}],
                columns=["time_bucket", "traffic_count"],
            ),
        ],
    )

    response = session_graph.fetch_session_graph_ch(
        analytics=analytics,
        project_id=PROJECT_ID,
        filters=WINDOW_FILTERS,
        interval="day",
        req_data_config={"type": "SYSTEM_METRIC", "id": "traffic"},
    )

    assert asked == [PROJECT_ID]
    assert len(analytics.calls) == 3
    assert "is_deleted = 1" in analytics.calls[0]["query"]
    assert "HAVING max(latest_is_deleted = 0) = 0" in analytics.calls[1]["query"]
    rollup_call = analytics.calls[2]
    assert "NOT IN %(excluded_session_ids)s" in rollup_call["query"]
    assert rollup_call["params"]["excluded_session_ids"] == (
        tombstoned_id,
        DELETED_A,
    )
    assert response["query_count"] == 3


def test_a_failed_deleted_session_lookup_excludes_nothing(monkeypatch):
    from tracer.services.attachments import session_deletion

    def refuse(project_id):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(session_deletion, "recent_deleted_overlay_session_ids", refuse)
    monkeypatch.setattr(session_deletion, "recent_deleted_pg_session_ids", refuse)
    analytics = _RecordingAnalytics(
        [], [], responses=[RuntimeError("clickhouse unavailable")]
    )

    excluded, queries = session_graph._rollup_excluded_session_ids(
        analytics, PROJECT_ID, WINDOW_FILTERS
    )
    assert excluded == []
    assert queries == 0


def test_failed_tombstone_read_still_applies_overlay_exclusions(monkeypatch):
    from tracer.services.attachments import session_deletion

    monkeypatch.setattr(
        session_deletion,
        "recent_deleted_overlay_session_ids",
        lambda _pid: [DELETED_A],
    )
    monkeypatch.setattr(
        session_deletion, "recent_deleted_pg_session_ids", lambda _pid: []
    )
    analytics = _RecordingAnalytics(
        [],
        [],
        responses=[
            RuntimeError("tombstone timeout"),
            SimpleNamespace(
                data=[{"time_bucket": datetime(2026, 6, 15), "traffic_count": 2}],
                columns=["time_bucket", "traffic_count"],
            ),
        ],
    )

    response = session_graph.fetch_session_graph_ch(
        analytics=analytics,
        project_id=PROJECT_ID,
        filters=WINDOW_FILTERS,
        interval="day",
        req_data_config={"type": "SYSTEM_METRIC", "id": "traffic"},
    )

    assert response["query_status"] == "complete"
    assert response["query_count"] == 1
    assert analytics.calls[1]["params"]["excluded_session_ids"] == (DELETED_A,)


def test_sessions_deleted_in_postgres_are_left_out_too(monkeypatch):
    from tracer.services.attachments import session_deletion

    overlay, postgres = [DELETED_A], [DELETED_B, "newer-than-the-limit"]
    monkeypatch.setattr(session_deletion, "EXCLUDED_SESSIONS_LIMIT", 2)
    monkeypatch.setattr(
        session_deletion, "recent_deleted_overlay_session_ids", lambda _id: overlay
    )
    monkeypatch.setattr(
        session_deletion, "recent_deleted_pg_session_ids", lambda _id: postgres
    )
    analytics = _RecordingAnalytics(
        [], [], responses=[SimpleNamespace(data=[], columns=[])]
    )

    # Together they stay within what one statement may bind.
    excluded, queries = session_graph._rollup_excluded_session_ids(
        analytics, PROJECT_ID, WINDOW_FILTERS
    )
    assert excluded == [DELETED_A, DELETED_B]
    assert queries == 1
    assert overlay == [DELETED_A]


def test_candidate_read_empty_skips_liveness_statement(monkeypatch):
    from tracer.services.attachments import session_deletion

    monkeypatch.setattr(
        session_deletion, "recent_deleted_overlay_session_ids", lambda _pid: []
    )
    monkeypatch.setattr(
        session_deletion, "recent_deleted_pg_session_ids", lambda _pid: []
    )
    analytics = _RecordingAnalytics(
        [],
        [],
        responses=[
            SimpleNamespace(data=[], columns=["session_id"]),
            SimpleNamespace(
                data=[{"time_bucket": datetime(2026, 6, 15), "traffic_count": 4}],
                columns=["time_bucket", "traffic_count"],
            ),
        ],
    )

    response = session_graph.fetch_session_graph_ch(
        analytics=analytics,
        project_id=PROJECT_ID,
        filters=WINDOW_FILTERS,
        interval="day",
        req_data_config={"type": "SYSTEM_METRIC", "id": "traffic"},
    )

    assert len(analytics.calls) == 2
    assert "is_deleted = 1" in analytics.calls[0]["query"]
    assert "FROM spans_per_session AS sps" in analytics.calls[1]["query"]
    assert response["query_count"] == 2


def test_tombstone_statements_send_server_caps_and_rollup_does_not(monkeypatch):
    from tracer.services.attachments import session_deletion

    monkeypatch.setattr(
        session_deletion, "recent_deleted_overlay_session_ids", lambda _pid: []
    )
    monkeypatch.setattr(
        session_deletion, "recent_deleted_pg_session_ids", lambda _pid: []
    )
    analytics = _RecordingAnalytics(
        [],
        [],
        responses=[
            SimpleNamespace(data=[{"session_id": DELETED_A}], columns=["session_id"]),
            SimpleNamespace(data=[{"session_id": DELETED_A}], columns=["session_id"]),
            SimpleNamespace(
                data=[{"time_bucket": datetime(2026, 6, 15), "traffic_count": 3}],
                columns=["time_bucket", "traffic_count"],
            ),
        ],
    )
    wall_ms = 4_000
    expected_sub_ms = min(session_graph.SESSION_GRAPH_EXCLUSION_WALL_MS, wall_ms // 2)

    session_graph.fetch_session_graph_ch(
        analytics=analytics,
        project_id=PROJECT_ID,
        filters=WINDOW_FILTERS,
        interval="day",
        req_data_config={"type": "SYSTEM_METRIC", "id": "traffic"},
        wall_deadline_ms=wall_ms,
    )

    assert len(analytics.calls) == 3
    for exclusion_call in analytics.calls[:2]:
        cap = exclusion_call["server_execution_cap_ms"]
        assert cap is not None and 0 < cap <= expected_sub_ms
        assert (
            exclusion_call["server_rows_to_read_cap"]
            == session_graph.SESSION_GRAPH_EXCLUSION_MAX_ROWS_TO_READ
        )
    assert analytics.calls[2]["server_execution_cap_ms"] is None
    assert analytics.calls[2]["server_rows_to_read_cap"] is None


def test_slow_exclusion_leaves_parent_wall_budget_for_rollup(monkeypatch):
    from tracer.services.attachments import session_deletion
    from tracer.services.clickhouse import read_budget

    monkeypatch.setattr(
        session_deletion, "recent_deleted_overlay_session_ids", lambda _pid: []
    )
    monkeypatch.setattr(
        session_deletion, "recent_deleted_pg_session_ids", lambda _pid: []
    )
    now = [100.0]
    monkeypatch.setattr(read_budget.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(session_graph, "monotonic", lambda: now[0])

    def advance_clock(call):
        cap = call["server_execution_cap_ms"]
        if cap is not None:
            now[0] += cap / 1000.0

    analytics = _RecordingAnalytics(
        [],
        [],
        responses=[
            SimpleNamespace(data=[{"session_id": DELETED_A}], columns=["session_id"]),
            SimpleNamespace(
                data=[{"time_bucket": datetime(2026, 6, 15), "traffic_count": 5}],
                columns=["time_bucket", "traffic_count"],
            ),
        ],
        on_call=advance_clock,
    )
    wall_ms = 10_000
    sub_budget = min(session_graph.SESSION_GRAPH_EXCLUSION_WALL_MS, wall_ms // 2)

    response = session_graph.fetch_session_graph_ch(
        analytics=analytics,
        project_id=PROJECT_ID,
        filters=WINDOW_FILTERS,
        interval="day",
        req_data_config={"type": "SYSTEM_METRIC", "id": "traffic"},
        wall_deadline_ms=wall_ms,
    )

    assert response["query_status"] == "complete"
    rollup_call = analytics.calls[-1]
    assert "FROM spans_per_session AS sps" in rollup_call["query"]
    assert rollup_call["timeout_ms"] >= wall_ms - sub_budget


def test_exclusion_reaches_analytics_service_with_caps_and_fails_open_on_timeout(
    monkeypatch,
):
    from clickhouse_driver.errors import ErrorCodes, ServerException

    from tracer.services.attachments import session_deletion
    from tracer.services.clickhouse import query_service

    monkeypatch.setattr(
        session_deletion, "recent_deleted_overlay_session_ids", lambda _pid: []
    )
    monkeypatch.setattr(
        session_deletion, "recent_deleted_pg_session_ids", lambda _pid: []
    )

    recorded_settings: list[dict[str, Any]] = []

    class _FakeCHClient:
        def execute_read_with_progress(
            self, query, params=None, timeout_ms=None, settings=None
        ):
            recorded_settings.append(dict(settings or {}))
            if "is_deleted = 1" in query:
                raise ServerException(
                    "Timeout exceeded", code=ErrorCodes.TIMEOUT_EXCEEDED
                )
            return (
                [(datetime(2026, 6, 15), 2)],
                [("time_bucket", "DateTime"), ("traffic_count", "UInt64")],
                None,
                0,
                0,
            )

    service = query_service.AnalyticsQueryService(ch_client=_FakeCHClient())

    response = session_graph.fetch_session_graph_ch(
        analytics=service,
        project_id=PROJECT_ID,
        filters=WINDOW_FILTERS,
        interval="day",
        req_data_config={"type": "SYSTEM_METRIC", "id": "traffic"},
        wall_deadline_ms=6_000,
    )

    assert response["query_status"] == "complete"
    assert len(recorded_settings) == 2
    excl_settings = recorded_settings[0]
    assert 0 < excl_settings["max_execution_time"] <= 3.0
    assert (
        excl_settings["max_rows_to_read"]
        == session_graph.SESSION_GRAPH_EXCLUSION_MAX_ROWS_TO_READ
    )


def test_tombstone_ids_take_priority_over_full_overlay_limit(monkeypatch):
    from tracer.services.attachments import session_deletion

    limit = session_deletion.EXCLUDED_SESSIONS_LIMIT
    overlay_ids = [f"overlay-{i:04d}" for i in range(limit)]
    tombstoned_id = "tombstoned-priority"
    monkeypatch.setattr(
        session_deletion,
        "recent_deleted_overlay_session_ids",
        lambda _pid: list(overlay_ids),
    )
    monkeypatch.setattr(
        session_deletion, "recent_deleted_pg_session_ids", lambda _pid: []
    )
    analytics = _RecordingAnalytics(
        [],
        [],
        responses=[
            SimpleNamespace(
                data=[{"session_id": tombstoned_id}], columns=["session_id"]
            ),
            SimpleNamespace(
                data=[{"session_id": tombstoned_id}], columns=["session_id"]
            ),
        ],
    )

    excluded, queries = session_graph._rollup_excluded_session_ids(
        analytics, PROJECT_ID, WINDOW_FILTERS
    )

    assert queries == 2
    assert len(excluded) == limit
    assert excluded[0] == tombstoned_id


def test_tombstone_reads_share_rollup_scan_window_and_skip_empty_window(monkeypatch):
    from tracer.services.attachments import session_deletion

    monkeypatch.setattr(
        session_deletion, "recent_deleted_overlay_session_ids", lambda _pid: []
    )
    monkeypatch.setattr(
        session_deletion, "recent_deleted_pg_session_ids", lambda _pid: []
    )
    off_hour_filters = [
        {
            "column_id": "created_at",
            "filter_config": {
                "filter_type": "datetime",
                "filter_op": "between",
                "filter_value": ["2026-06-15T01:23:45Z", "2026-06-15T04:12:00Z"],
            },
        }
    ]
    analytics = _RecordingAnalytics(
        [],
        [],
        responses=[
            SimpleNamespace(data=[{"session_id": DELETED_A}], columns=["session_id"]),
            SimpleNamespace(data=[{"session_id": DELETED_A}], columns=["session_id"]),
            SimpleNamespace(
                data=[{"time_bucket": datetime(2026, 6, 15), "traffic_count": 1}],
                columns=["time_bucket", "traffic_count"],
            ),
        ],
    )

    session_graph.fetch_session_graph_ch(
        analytics=analytics,
        project_id=PROJECT_ID,
        filters=off_hour_filters,
        interval="hour",
        req_data_config={"type": "SYSTEM_METRIC", "id": "traffic"},
    )

    cand_params, live_params, rollup_params = [c["params"] for c in analytics.calls]
    assert cand_params["rollup_scan_start"] == rollup_params["rollup_scan_start"]
    assert cand_params["rollup_scan_end"] == rollup_params["rollup_scan_end"]
    assert live_params["rollup_scan_start"] == rollup_params["rollup_scan_start"]
    assert live_params["rollup_scan_end"] == rollup_params["rollup_scan_end"]

    empty_filters = [
        {
            "column_id": "created_at",
            "filter_config": {
                "filter_type": "datetime",
                "filter_op": "between",
                "filter_value": ["2026-06-15T05:00:00Z", "2026-06-15T05:00:00Z"],
            },
        }
    ]
    empty_analytics = _RecordingAnalytics([], [])
    empty_response = session_graph.fetch_session_graph_ch(
        analytics=empty_analytics,
        project_id=PROJECT_ID,
        filters=empty_filters,
        interval="hour",
        req_data_config={"type": "SYSTEM_METRIC", "id": "traffic"},
    )
    assert empty_analytics.calls == []
    assert empty_response["query_count"] == 0


def test_dispatch_still_rejects_a_statement_missing_its_metric_column():
    from tracer.services.clickhouse.bounded_graph_reads import BoundedGraphReadError

    rows = [{"time_bucket": datetime(2026, 6, 15), "traffic_count": 4}]

    with pytest.raises(BoundedGraphReadError):
        _fetch("error_rate", rows, ["time_bucket", "traffic_count"])
