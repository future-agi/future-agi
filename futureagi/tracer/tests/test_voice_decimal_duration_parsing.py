"""Unit tests for safe decimal and malformed voice call duration parsing."""

from __future__ import annotations

import math

import pytest

from tracer.models.observability_provider import ProviderChoices
from tracer.services.observability_providers import (
    ObservabilityService,
    _parse_duration_seconds,
)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [
        (45, 45),
        (0, 0),
        (45.5, 45),
        (45.9, 45),
        ("45", 45),
        ("0", 0),
        ("0.0", 0),
        ("45.5", 45),
        (" 45.9 ", 45),
        ("120.75", 120),
        (None, None),
        ("", None),
        ("   ", None),
        (True, None),
        (False, None),
        ("NaN", None),
        ("nan", None),
        ("inf", None),
        ("-inf", None),
        ("Infinity", None),
        (float("nan"), None),
        (float("inf"), None),
        (float("-inf"), None),
        ("not-a-number", None),
        ({"seconds": 10}, None),
        ([10], None),
    ],
)
def test_parse_duration_seconds_handles_valid_decimal_and_malformed_values(
    raw_value, expected
):
    assert _parse_duration_seconds(raw_value) == expected


@pytest.mark.unit
def test_parse_duration_seconds_supports_scale_divisor_rounding_and_overflow():
    assert _parse_duration_seconds("1.5", scale=60.0, round_result=True) == 90
    assert _parse_duration_seconds("45500.5", divisor=1000.0) == 45
    assert _parse_duration_seconds(114000, divisor=1000.0) == 114
    assert _parse_duration_seconds(1e308, scale=60.0, round_result=True) is None
    assert _parse_duration_seconds(math.nan, scale=60.0, round_result=True) is None


@pytest.mark.unit
@pytest.mark.parametrize(
    ("raw_duration", "expected"),
    [
        ("45.5", 45),
        ("0.0", 0),
        (45.9, 45),
        ("45", 45),
        ("", None),
        ("   ", None),
        ("NaN", None),
        ("inf", None),
        ("-inf", None),
        (float("nan"), None),
        (float("inf"), None),
        ("invalid", None),
        (True, None),
        (None, None),
    ],
)
def test_process_raw_logs_otlp_path_parses_decimal_and_invalid_call_duration(
    raw_duration, expected
):
    processed = ObservabilityService.process_raw_logs(
        {},
        "vapi",
        span_attributes={
            "call.duration": raw_duration,
            "call.status": "ended",
            "metadata": {"call_execution_id": "call-otlp-1"},
        },
    )

    assert processed["call_id"] == "call-otlp-1"
    assert processed["duration_seconds"] == expected


@pytest.mark.unit
@pytest.mark.parametrize(
    ("raw_duration", "expected"),
    [
        ("45.5", 45),
        ("120", 120),
        (0, 0),
        ("", None),
        ("NaN", None),
        ("inf", None),
        ("invalid", None),
        (None, None),
    ],
)
def test_process_twilio_raw_parses_decimal_and_invalid_duration(raw_duration, expected):
    processed = ObservabilityService.process_raw_logs(
        {
            "sid": "CA123",
            "to": "+15555550100",
            "from": "+15555550000",
            "status": "completed",
            "start_time": "2026-12-01T10:00:00Z",
            "duration": raw_duration,
            "price": "-0.05",
        },
        ProviderChoices.TWILIO,
    )

    assert processed["call_id"] == "CA123"
    assert processed["duration_seconds"] == expected


@pytest.mark.unit
@pytest.mark.parametrize(
    ("raw_call_length", "expected"),
    [
        ("1.5", 90),
        (2.25, 135),
        ("", None),
        ("NaN", None),
        ("inf", None),
        ("bad", None),
        (1e308, None),
        (None, None),
    ],
)
def test_process_bland_raw_parses_decimal_and_invalid_call_length(
    raw_call_length, expected
):
    processed = ObservabilityService.process_raw_logs(
        {
            "call_id": "bland-1",
            "to": "+15555550100",
            "status": "completed",
            "created_at": "2026-12-01T10:00:00Z",
            "call_length": raw_call_length,
            "transcripts": [],
        },
        ProviderChoices.BLAND,
    )

    assert processed["call_id"] == "bland-1"
    assert processed["duration_seconds"] == expected


@pytest.mark.unit
@pytest.mark.parametrize(
    ("raw_duration", "expected"),
    [
        ("45.5", 45),
        (45.9, 45),
        (120, 120),
        ("", None),
        ("NaN", None),
        ("bad", None),
        (None, None),
    ],
)
def test_process_eleven_labs_raw_parses_decimal_and_invalid_duration(
    raw_duration, expected
):
    processed = ObservabilityService.process_raw_logs(
        {
            "conversation_id": "conv-1",
            "agent_id": "agent-1",
            "status": "done",
            "metadata": {
                "start_time_unix_secs": 1733047200,
                "call_duration_secs": raw_duration,
            },
            "transcript": [],
        },
        ProviderChoices.ELEVEN_LABS,
    )

    assert processed["call_id"] == "conv-1"
    assert processed["duration_seconds"] == expected


@pytest.mark.unit
@pytest.mark.parametrize(
    ("raw_duration_ms", "expected"),
    [
        ("45500.5", 45),
        (90000, 90),
        ("", None),
        ("NaN", None),
        ("inf", None),
        (True, None),
        ("bad", None),
        (None, None),
    ],
)
def test_process_retell_logs_parses_decimal_and_invalid_duration_ms(
    raw_duration_ms, expected
):
    processed = ObservabilityService.process_raw_logs(
        {
            "call_id": "ret-1",
            "call_status": "ended",
            "start_timestamp": 1733047200000,
            "end_timestamp": 1733047290000,
            "duration_ms": raw_duration_ms,
            "transcript_with_tool_calls": [],
        },
        ProviderChoices.RETELL,
    )

    assert processed["call_id"] == "ret-1"
    assert processed["duration_seconds"] == expected
