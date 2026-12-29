"""Unit tests for dashboard time-bucket ceiling and granularity coarsening."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from tracer.serializers.dashboard import DASHBOARD_GRANULARITIES
from tracer.services.clickhouse.query_builders.dashboard import _generate_time_buckets
from tracer.views.dashboard import (
    _DASHBOARD_MAX_TIME_BUCKETS,
    _dashboard_bounded_granularity,
)


@pytest.mark.unit
def test_generate_time_buckets_respects_limit_early_stop():
    now = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
    start = now - timedelta(days=90)
    capped = _generate_time_buckets(
        start, now, "minute", limit=_DASHBOARD_MAX_TIME_BUCKETS
    )
    assert len(capped) == _DASHBOARD_MAX_TIME_BUCKETS + 1

    short_start = now - timedelta(hours=3)
    assert _generate_time_buckets(short_start, now, "hour", limit=10) == (
        _generate_time_buckets(short_start, now, "hour")
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("requested", "days", "expected"),
    [
        ("minute", 30, "hour"),
        ("minute", 89, "hour"),
        ("minute", 7, "minute"),
        ("hour", 90, "hour"),
        ("day", 30, "day"),
        ("week", 365, "week"),
    ],
)
def test_dashboard_bounded_granularity_coarsens_only_above_ceiling(
    requested, days, expected
):
    now = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
    start = now - timedelta(days=days)
    got = _dashboard_bounded_granularity(requested, start, now)
    assert got == expected
    assert got in DASHBOARD_GRANULARITIES


@pytest.mark.unit
def test_dashboard_bounded_granularity_keeps_minute_for_unaligned_seven_days():
    now = datetime(2026, 6, 1, 0, 0, 30, 123456, tzinfo=UTC)
    start = now - timedelta(days=7)
    assert _dashboard_bounded_granularity("minute", start, now) == "minute"


@pytest.mark.unit
def test_dashboard_bounded_granularity_returns_none_when_even_month_exceeds_ceiling():
    start = datetime(1000, 1, 1, 0, 0, tzinfo=UTC)
    end = datetime(2000, 1, 1, 0, 0, tzinfo=UTC)
    assert _dashboard_bounded_granularity("minute", start, end) is None
