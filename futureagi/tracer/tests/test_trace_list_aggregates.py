"""The aggregates field of the trace prototype list."""

from __future__ import annotations

import pytest

from tracer.serializers.trace import TracePrototypeListResultSerializer


@pytest.mark.unit
class TestTracePrototypeListResultSerializerAggregates:
    def test_accepts_populated_zero_and_null_aggregates(self) -> None:
        base_payload = {
            "column_config": [],
            "metadata": {"total_rows": 0},
            "table": [],
        }

        zeroed = TracePrototypeListResultSerializer(
            data={
                **base_payload,
                "aggregates": {
                    "total_traces": 0,
                    "total_cost": 0.0,
                    "avg_cost": 0.0,
                    "avg_tokens": 0.0,
                    "avg_latency": 0.0,
                },
            }
        )
        assert zeroed.is_valid(), zeroed.errors
        assert zeroed.validated_data["aggregates"]["total_traces"] == 0

        nullable = TracePrototypeListResultSerializer(
            data={**base_payload, "aggregates": None}
        )
        assert nullable.is_valid(), nullable.errors
        assert nullable.validated_data["aggregates"] is None
