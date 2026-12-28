"""Parity tests for OTLP/LiveKit voice call duration fallback."""

from datetime import UTC, datetime, timedelta

import pytest

from tracer.services.clickhouse.query_builders.filters import ClickHouseFilterBuilder
from tracer.services.clickhouse.query_builders.voice_filter_expressions import (
    VOICE_DURATION_FILTER_EXPRESSION,
)
from tracer.views.trace import _backfill_span_call_times


@pytest.mark.unit
def test_backfill_span_call_times_truncates_whole_seconds():
    start = datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC)
    end = start + timedelta(seconds=125, milliseconds=400)
    processed_log = {"started_at": None, "duration_seconds": None}

    _backfill_span_call_times(processed_log, {"start_time": start, "end_time": end})

    assert processed_log["duration_seconds"] == 125
    assert processed_log["started_at"] == start.isoformat()


@pytest.mark.unit
def test_backfill_span_call_times_avoids_float_truncation_on_fractional_start():
    start = datetime(2026, 12, 1, 10, 0, 0, 100001, tzinfo=UTC)
    end = start + timedelta(seconds=125)
    processed_log = {"started_at": None, "duration_seconds": None}

    _backfill_span_call_times(processed_log, {"start_time": start, "end_time": end})

    assert processed_log["duration_seconds"] == 125


@pytest.mark.unit
def test_backfill_span_call_times_preserves_existing_duration_and_clamps_negative():
    start = datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC)
    end = start + timedelta(seconds=125)

    existing = {"started_at": "2026-12-01T09:59:00+00:00", "duration_seconds": 90}
    _backfill_span_call_times(existing, {"start_time": start, "end_time": end})
    assert existing["duration_seconds"] == 90
    assert existing["started_at"] == "2026-12-01T09:59:00+00:00"

    reversed_times = {"started_at": None, "duration_seconds": None}
    _backfill_span_call_times(reversed_times, {"start_time": end, "end_time": start})
    assert reversed_times["duration_seconds"] == 0

    missing_end = {"started_at": None, "duration_seconds": None}
    _backfill_span_call_times(missing_end, {"start_time": start, "end_time": None})
    assert missing_end["duration_seconds"] is None


@pytest.mark.unit
def test_voice_duration_filter_expression_wired_into_filter_builder():
    assert (
        ClickHouseFilterBuilder.VOICE_SYSTEM_METRIC_EXPRS["duration"]
        == VOICE_DURATION_FILTER_EXPRESSION
    )
    root_expr = ClickHouseFilterBuilder.VOICE_PUBLIC_ROOT_SYSTEM_METRIC_EXPRS[
        "duration"
    ]
    assert VOICE_DURATION_FILTER_EXPRESSION in root_expr
