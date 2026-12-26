"""Tests for timezone-aligned daily trend bucketing in Score Analytics."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from model_hub.models.choices import AnnotationTypeChoices
from tracer.serializers.score_analytics import ScoreAnalyticsQuerySerializer
from tracer.services import score_analytics


def test_daily_trend_uses_requested_timezone_offset():
    pacific = timezone(timedelta(hours=-8))
    ist = timezone(timedelta(hours=5, minutes=30))
    # 2026-11-02 03:30 UTC is 2026-11-01 19:30 PST (-08:00)
    late_pacific_utc = datetime(2026, 11, 2, 3, 30, tzinfo=UTC)
    # 2026-11-01 20:00 UTC is 2026-11-02 01:30 IST (+05:30)
    early_ist_utc = datetime(2026, 11, 1, 20, 0, tzinfo=UTC)

    utc_points = score_analytics.daily_trend(
        [(late_pacific_utc, 4.0)],
        "numeric",
    )
    assert [point["date"] for point in utc_points] == ["2026-11-02"]

    pacific_points = score_analytics.daily_trend(
        [(late_pacific_utc, 4.0)],
        "numeric",
        tz=pacific,
    )
    assert [point["date"] for point in pacific_points] == ["2026-11-01"]
    assert pacific_points[0]["mean"] == 4.0

    ist_points = score_analytics.daily_trend(
        [(early_ist_utc, ["pass"])],
        "categorical",
        ["pass", "fail"],
        tz=ist,
    )
    assert [point["date"] for point in ist_points] == ["2026-11-02"]
    assert ist_points[0]["ratios"][0] == {"value": "pass", "ratio": 1.0}


def test_score_analytics_buckets_trend_in_request_window_timezone():
    pacific = timezone(timedelta(hours=-8))
    start = datetime(2026, 11, 1, 0, 0, tzinfo=pacific)
    end = datetime(2026, 11, 2, 0, 0, tzinfo=pacific)
    label = SimpleNamespace(
        id=uuid.uuid4(),
        name="Quality",
        type=AnnotationTypeChoices.NUMERIC.value,
        settings={"min": 0, "max": 5},
    )
    # 2026-11-02 03:00 UTC falls inside [2026-11-01 00:00-08:00, 2026-11-02 00:00-08:00)
    rows = [
        (
            {"value": 4.5},
            datetime(2026, 11, 2, 3, 0, tzinfo=UTC),
            uuid.uuid4(),
            None,
            "trace",
        )
    ]

    with (
        patch.object(score_analytics, "project_labels", return_value=([label], False)),
        patch.object(score_analytics, "project_scores", return_value=[]),
        patch.object(score_analytics, "_label_rows", return_value=rows),
    ):
        report = score_analytics.score_analytics(
            project=SimpleNamespace(id=uuid.uuid4()),
            organization=SimpleNamespace(id=uuid.uuid4()),
            start=start,
            end=end,
            label=label,
        )

    assert [point["date"] for point in report["trend"]] == ["2026-11-01"]
    assert report["trend"][0]["n"] == 1
    assert report["trend"][0]["mean"] == 4.5


def test_query_serializer_preserves_aware_offset_for_trend_bucketing():
    serializer = ScoreAnalyticsQuerySerializer(
        data={
            "project_id": str(uuid.uuid4()),
            "start_date": "2026-11-01T00:00:00.000+05:30",
            "end_date": "2026-11-03T00:00:00.000+05:30",
        }
    )
    assert serializer.is_valid(), serializer.errors
    start = serializer.validated_data["start_date"]
    end = serializer.validated_data["end_date"]
    assert start.utcoffset() == timedelta(hours=5, minutes=30)
    assert end.utcoffset() == timedelta(hours=5, minutes=30)

    label = SimpleNamespace(
        id=uuid.uuid4(),
        name="Quality",
        type=AnnotationTypeChoices.NUMERIC.value,
        settings={"min": 0, "max": 5},
    )
    # 2026-11-01 20:00 UTC is 2026-11-02 01:30 +05:30
    rows = [
        (
            {"value": 3.0},
            datetime(2026, 11, 1, 20, 0, tzinfo=UTC),
            uuid.uuid4(),
            None,
            "trace",
        )
    ]
    with (
        patch.object(score_analytics, "project_labels", return_value=([label], False)),
        patch.object(score_analytics, "project_scores", return_value=[]),
        patch.object(score_analytics, "_label_rows", return_value=rows),
    ):
        report = score_analytics.score_analytics(
            project=SimpleNamespace(id=uuid.uuid4()),
            organization=SimpleNamespace(id=uuid.uuid4()),
            start=start,
            end=end,
            label=label,
        )

    assert [point["date"] for point in report["trend"]] == ["2026-11-02"]
    assert report["trend"][0]["n"] == 1
    assert report["trend"][0]["mean"] == 3.0
