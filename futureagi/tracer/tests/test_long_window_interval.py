from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from tracer.services.trajectdb.query_builders.dashboard_view_helpers import (
    long_window_interval,
)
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
