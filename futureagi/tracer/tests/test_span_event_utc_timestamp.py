"""Backend gRPC span event timestamps are serialized with explicit UTC offset."""

from datetime import UTC, datetime

from tracer.utils.trace_ingestion import _parse_span_event


def test_parse_span_event_includes_utc_offset():
    ts_ns = 1_766_484_000_000_000_000  # 2025-12-23T10:00:00+00:00
    parsed = _parse_span_event({"name": "checkpoint", "time_unix_nano": ts_ns})
    assert (
        parsed["timestamp"] == datetime.fromtimestamp(ts_ns / 1e9, tz=UTC).isoformat()
    )
    assert parsed["timestamp"].endswith("+00:00")


def test_parse_span_event_without_time_returns_none():
    parsed = _parse_span_event({"name": "checkpoint", "time_unix_nano": 0})
    assert parsed["timestamp"] is None
