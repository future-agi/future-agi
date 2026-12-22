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

    async def test_send_metrics_data_stops_when_socket_closes_mid_batch(self):
        consumer = GraphDataConsumer()
        consumer.graph = "charts"

        async def close_during_traffic():
            consumer._guard.closed = True

        consumer.send_traffic_data = AsyncMock(side_effect=close_during_traffic)
        consumer.send_latency_data = AsyncMock()
        consumer.send_cost_data = AsyncMock()
        consumer.send_tokens_data = AsyncMock()
        consumer.send_evaluation_data = AsyncMock()

        await consumer.send_metrics_data()

        consumer.send_traffic_data.assert_awaited_once()
        consumer.send_latency_data.assert_not_awaited()
        consumer.send_cost_data.assert_not_awaited()
        consumer.send_tokens_data.assert_not_awaited()
        consumer.send_evaluation_data.assert_not_awaited()

    async def test_send_traffic_data_skips_send_when_closed_during_fetch(self):
        consumer = GraphDataConsumer()
        consumer.scope = {}
        consumer.project_id = "proj-1"
        consumer.interval = "hour"
        consumer.filters = []
        consumer.send_json = AsyncMock()

        async def close_on_fetch(*_args, **_kwargs):
            consumer._guard.closed = True
            return [{"timestamp": "2026-06-15T10:00:00Z", "traffic": 5}]

        consumer.fetch_data = AsyncMock(side_effect=close_on_fetch)

        await consumer.send_traffic_data()

        consumer.send_json.assert_not_awaited()

    async def test_send_if_open_checks_session_guard_before_sending(self):
        consumer = GraphDataConsumer()
        consumer.scope = {"auth_token_id": "tok-1"}
        consumer.send_json = AsyncMock()
        consumer._guard.ensure_live = AsyncMock(return_value=False)

        await consumer._send_if_open({"project_id": "proj-1"})

        consumer._guard.ensure_live.assert_awaited_once_with(inbound=False)
        consumer.send_json.assert_not_awaited()

        consumer._guard.ensure_live = AsyncMock(return_value=True)
        await consumer._send_if_open({"project_id": "proj-1"})

        consumer._guard.ensure_live.assert_awaited_once_with(inbound=False)
        consumer.send_json.assert_awaited_once_with({"project_id": "proj-1"})
