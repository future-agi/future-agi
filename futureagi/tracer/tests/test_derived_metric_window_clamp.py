"""A window ending slightly ahead of the server's clock reads as ending now."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from tracer.serializers.derived_metric import (
    MetricPreviewRequestSerializer,
    MetricWindowSerializer,
)
from tracer.services.derived_metrics import reads

NOW = datetime(2026, 12, 23, 12, 7, 30, tzinfo=UTC)


def _validate(serializer_class, start, end):
    serializer = serializer_class(
        data={"window_start": start.isoformat(), "window_end": end.isoformat()}
    )
    with patch("django.utils.timezone.now", return_value=NOW):
        valid = serializer.is_valid()
    return valid, serializer


@pytest.mark.parametrize(
    "serializer_class", [MetricWindowSerializer, MetricPreviewRequestSerializer]
)
def test_an_end_a_few_seconds_ahead_is_clamped_to_now(serializer_class):
    valid, serializer = _validate(
        serializer_class, NOW - timedelta(hours=6), NOW + timedelta(seconds=5)
    )

    assert valid, serializer.errors
    assert serializer.validated_data["window_end"] == NOW


def test_an_end_beyond_the_bucket_is_still_refused():
    valid, serializer = _validate(
        MetricWindowSerializer,
        NOW - timedelta(hours=1),
        NOW + reads.QUARTER + timedelta(seconds=1),
    )

    assert not valid
    assert "Only closed windows can be read." in str(serializer.errors)


def test_a_start_in_the_future_keeps_the_closed_window_error():
    valid, serializer = _validate(
        MetricWindowSerializer,
        NOW + timedelta(seconds=1),
        NOW + timedelta(seconds=5),
    )

    assert not valid
    assert "Only closed windows can be read." in str(serializer.errors)
    assert "Window end must follow its start." not in str(serializer.errors)


def test_a_clamped_end_reads_the_same_window_as_an_end_just_before_now():
    start = NOW - timedelta(days=7)
    _valid, ahead = _validate(MetricWindowSerializer, start, NOW + timedelta(seconds=5))

    with patch("django.utils.timezone.now", return_value=NOW):
        clamped = reads.effective_window(start, ahead.validated_data["window_end"])
        before_now = reads.effective_window(start, NOW - timedelta(seconds=1))

    assert clamped == before_now
