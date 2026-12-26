from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from tracer.services.clickhouse import exact_graph_reads, graph_dispatch
from tracer.services.clickhouse.query_builders.base import long_window_interval
from tracer.views.dashboard import _read_dashboard_snapshot


@pytest.mark.unit
@pytest.mark.parametrize(
    ("requested", "days", "expected"),
    [
        ("minute", 180, "week"),
        ("hour", 180, "week"),
        ("day", 180, "week"),
        ("unexpected", 180, "week"),
        ("week", 180, "week"),
        ("month", 180, "month"),
        ("year", 365, "year"),
        ("day", 90, "day"),
        ("month", 90, "month"),
    ],
)
def test_long_window_interval_preserves_coarse_intervals(requested, days, expected):
    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = start + timedelta(days=days)
    assert long_window_interval(requested, start, end) == expected
    assert (
        exact_graph_reads._effective_graph_interval(requested, start, end) == expected
    )


@pytest.mark.unit
def test_validated_raw_graph_interval_preserves_month_on_long_window():
    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = start + timedelta(days=180)
    assert (
        graph_dispatch._validated_raw_graph_interval(
            interval="month", start_date=start, end_date=end
        )
        == "month"
    )
    assert (
        graph_dispatch._validated_raw_graph_interval(
            interval="day", start_date=start, end_date=end
        )
        == "week"
    )


@pytest.mark.unit
def test_bucket_interval_rolling_deploy_stamp_and_strip():
    month_id = {"interval": "month"}
    day_id = {"interval": "day"}

    raw_dict = {"metric_name": "latency", "data": []}
    assert not graph_dispatch._snapshot_keeps_coarse_interval(
        "observe-system-graph", month_id, raw_dict
    )
    assert graph_dispatch._snapshot_keeps_coarse_interval(
        "observe-system-graph", day_id, raw_dict
    )
    assert (
        graph_dispatch.stamp_exact_bucket_interval(
            "observe-system-graph", "day", raw_dict
        )
        is raw_dict
    )
    stamped_dict = graph_dispatch.stamp_exact_bucket_interval(
        "observe-system-graph", "month", raw_dict
    )
    assert graph_dispatch._snapshot_keeps_coarse_interval(
        "observe-system-graph", month_id, stamped_dict
    )
    assert graph_dispatch._without_exact_bucket_interval(stamped_dict) == raw_dict

    raw_list = [{"name": "pass", "data": []}, {"name": "fail", "data": []}]
    assert not graph_dispatch._snapshot_keeps_coarse_interval(
        "observe-eval-chart-series", month_id, raw_list
    )
    stamped_list = graph_dispatch.stamp_exact_bucket_interval(
        "observe-eval-chart-series", "month", raw_list
    )
    assert graph_dispatch._snapshot_keeps_coarse_interval(
        "observe-eval-chart-series", month_id, stamped_list
    )
    assert not graph_dispatch._snapshot_keeps_coarse_interval(
        "observe-eval-chart-series", month_id, [stamped_list[0], raw_list[1]]
    )
    assert graph_dispatch._without_exact_bucket_interval(stamped_list) == raw_list


@pytest.mark.unit
def test_dashboard_snapshot_rejects_weekly_payload_for_month_request():
    captured = {}

    def fake_read(*args, **kwargs):
        captured["accept"] = kwargs["accept_snapshot"]
        return {"granularity": "month"}

    identity = {
        "trace_snapshot_semantics": "physical-latest-complete-series-v4",
        "query_config": {"granularity": "month"},
    }
    with patch(
        "tracer.views.dashboard.read_or_schedule_exact_snapshot",
        side_effect=fake_read,
    ):
        _read_dashboard_snapshot(
            {"granularity": "month"},
            identity,
            namespace="dashboard-query",
            refresh=False,
        )

    accept = captured["accept"]
    assert accept is not None
    assert accept({"granularity": "month"}) is True
    assert accept({"granularity": "week"}) is False
