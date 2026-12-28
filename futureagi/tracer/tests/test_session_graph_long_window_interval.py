"""Unit tests for weekly bucketing on long-window Sessions system-metric graphs."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from tracer.services.clickhouse import session_graph

PROJECT_ID = "7c3a2b11-0000-4000-8000-00000000c199"


def _window_filter(days: int) -> list[dict]:
    end = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    start = end - timedelta(days=days)
    return [
        {
            "column_id": "created_at",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "datetime",
                "filter_op": "between",
                "filter_value": [start.isoformat(), end.isoformat()],
            },
        }
    ]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("days", "requested", "expected"),
    [
        (180, "day", "week"),
        (200, "hour", "week"),
        (91, "day", "week"),
        (90, "day", "day"),
        (30, "hour", "hour"),
    ],
)
def test_windowed_interval_coarsens_only_above_ninety_days(days, requested, expected):
    assert session_graph._windowed_interval(_window_filter(days), requested) == expected


@pytest.mark.unit
@pytest.mark.parametrize(
    "metric_id",
    ["session_count", "traffic", "error_rate", "avg_duration"],
)
def test_rollup_system_metrics_promote_long_windows_to_week(monkeypatch, metric_id):
    seen_intervals: list[str] = []

    def fake_rollup(**kwargs):
        seen_intervals.append(kwargs["interval"])
        return {"graph_data": [], "query_provenance": "materialized_rollup"}

    monkeypatch.setattr(session_graph, "_fetch_rollup_system_metric_graph", fake_rollup)
    monkeypatch.setattr(
        session_graph, "_rollup_excluded_session_ids", lambda *_a, **_kw: ([], 0)
    )
    analytics = SimpleNamespace(supports_per_query_read_settings=True)

    session_graph.fetch_session_graph_ch(
        analytics=analytics,
        project_id=PROJECT_ID,
        filters=_window_filter(180),
        interval="day",
        req_data_config={"type": "SYSTEM_METRIC", "id": metric_id},
    )
    session_graph.fetch_session_graph_ch(
        analytics=analytics,
        project_id=PROJECT_ID,
        filters=_window_filter(30),
        interval="hour",
        req_data_config={"type": "SYSTEM_METRIC", "id": metric_id},
    )

    assert seen_intervals == ["week", "hour"]


@pytest.mark.unit
def test_rollup_without_per_query_settings_degrades_before_window_parse(monkeypatch):
    def fail_window(_filters, _interval):
        raise AssertionError("_windowed_interval should not run when lane degrades")

    monkeypatch.setattr(session_graph, "_windowed_interval", fail_window)
    analytics = SimpleNamespace(supports_per_query_read_settings=False)

    payload = session_graph.fetch_session_graph_ch(
        analytics=analytics,
        project_id=PROJECT_ID,
        filters=_window_filter(180),
        interval="day",
        req_data_config={"type": "SYSTEM_METRIC", "id": "session_count"},
    )
    assert payload["query_provenance"] == "server_read_policy_unavailable"


@pytest.mark.unit
def test_avg_traces_per_session_promotes_long_windows_to_week(monkeypatch):
    seen_intervals: list[str] = []

    def fake_system(**kwargs):
        seen_intervals.append(kwargs["interval"])
        return {"graph_data": []}

    monkeypatch.setattr(session_graph, "_fetch_system_metric_graph", fake_system)
    analytics = SimpleNamespace(supports_per_query_read_settings=True)

    res_long = session_graph.fetch_session_graph_ch(
        analytics=analytics,
        project_id=PROJECT_ID,
        filters=_window_filter(200),
        interval="hour",
        req_data_config={"type": "SYSTEM_METRIC", "id": "avg_traces_per_session"},
    )
    res_short = session_graph.fetch_session_graph_ch(
        analytics=analytics,
        project_id=PROJECT_ID,
        filters=_window_filter(30),
        interval="hour",
        req_data_config={"type": "SYSTEM_METRIC", "id": "avg_traces_per_session"},
    )

    assert seen_intervals == ["week", "hour"]
    assert res_long["query_provenance"] == "bounded_candidates"
    assert res_short["query_provenance"] == "bounded_candidates"
