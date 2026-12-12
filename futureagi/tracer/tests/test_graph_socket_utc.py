"""Unit tests for GraphDataConsumer UTC timestamp normalization and dispatch."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from tracer.socket import (
    GraphDataConsumer,
    _format_utc_timestamp,
    _parse_utc_timestamp,
)


class TestGraphSocketUtcHelpers:
    def test_format_utc_timestamp_naive_and_aware(self):
        naive = datetime(2026, 6, 15, 10, 30, 0)
        assert _format_utc_timestamp(naive) == "2026-06-15T10:30:00Z"

        plus_offset = datetime(
            2026, 6, 15, 16, 0, 0, tzinfo=timezone(timedelta(hours=5, minutes=30))
        )
        assert _format_utc_timestamp(plus_offset) == "2026-06-15T10:30:00Z"

    def test_parse_utc_timestamp_normalizes_z_and_offsets(self):
        assert _parse_utc_timestamp("2026-06-15T10:30:00Z") == datetime(
            2026, 6, 15, 10, 30, 0
        )
        assert _parse_utc_timestamp("2026-06-15T16:00:00+05:30") == datetime(
            2026, 6, 15, 10, 30, 0
        )
        assert _parse_utc_timestamp("2026-06-15T10:30:00") == datetime(
            2026, 6, 15, 10, 30, 0
        )


@pytest.mark.asyncio
class TestGraphDataConsumerMetrics:
    async def test_send_metrics_data_trace_invokes_evaluation_once(self):
        consumer = GraphDataConsumer()
        consumer.graph = "trace"
        consumer.send_evaluation_data = AsyncMock()
        consumer.send_traffic_data = AsyncMock()

        await consumer.send_metrics_data()

        consumer.send_evaluation_data.assert_awaited_once()
        consumer.send_traffic_data.assert_not_awaited()

    async def test_generate_complete_timeline_emits_explicit_utc_z(self):
        consumer = GraphDataConsumer()
        consumer.interval = "hour"
        consumer.filters = [
            {
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [
                        "2026-06-15T10:00:00.000Z",
                        "2026-06-15T12:00:00.000Z",
                    ],
                }
            }
        ]
        raw = [
            {"timestamp": "2026-06-15T10:15:00Z", "traffic": 7},
            {"timestamp": "2026-06-15T12:45:00+00:00", "traffic": 3},
        ]

        filled = await consumer.generate_complete_timeline(raw, "traffic")

        assert filled == [
            {"timestamp": "2026-06-15T10:00:00Z", "traffic": 7},
            {"timestamp": "2026-06-15T11:00:00Z", "traffic": 0},
            {"timestamp": "2026-06-15T12:00:00Z", "traffic": 3},
        ]
