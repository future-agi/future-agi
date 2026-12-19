import json
from datetime import UTC, datetime

from tracer.serializers.trace import (
    TraceListTableRowSerializer,
    TraceObserveListResponseSerializer,
    TraceVoiceCallListResponseSerializer,
    TraceVoiceCallRowSerializer,
)
from tracer.utils.helper import get_default_trace_config


def _config():
    return json.loads(json.dumps(get_default_trace_config(), default=str))


def test_trace_row_pins_core_cells_and_preserves_extras():
    row = {
        "trace_id": "t-1",
        "trace_name": "checkout",
        "start_time": datetime(2026, 1, 1, tzinfo=UTC),
        "created_at": "2026-01-01T00:00:00Z",
        "latency": 1.5,
        "status": "OK",
        "tags": ["a"],
        "eval-id": {"pass": 3},
        "llm.model": ["x", "y"],
    }
    data = TraceListTableRowSerializer(row).data
    assert data["trace_name"] == "checkout"
    assert data["eval-id"] == {"pass": 3}
    assert data["llm.model"] == ["x", "y"]

    # Real ClickHouse rows emit naive ISO or space-separated timestamps without Z.
    for ts in (
        "2026-01-01T00:00:00",
        "2026-01-01T00:00:00.123456",
        "2026-01-01 00:00:00",
        "2026-01-01T00:00:00Z",
        None,
    ):
        valid = TraceListTableRowSerializer(
            data={"trace_id": "t-1", "start_time": ts, "latency": None}
        )
        assert valid.is_valid(), valid.errors

    bad = TraceListTableRowSerializer(data={"latency": {"wrong": "shape"}})
    assert not bad.is_valid()


def test_voice_row_pins_core_cells_and_preserves_extras():
    row = {
        "id": "t-1",
        "trace_id": "t-1",
        "phone_number": "+15550100",
        "customer_name": "+15550100",
        "status": "completed",
        "started_at": "2026-01-01T00:00:00Z",
        "created_at": "2026-01-01T00:00:00Z",
        "ended_at": "2026-01-01T00:00:42Z",
        "duration_seconds": 42,
        "cost_cents": 1.25,
        "observation_span": [
            {"id": "s-1", "observation_type": "conversation", "parent_span_id": None}
        ],
        "custom.attr": 7,
    }
    data = TraceVoiceCallRowSerializer(row).data
    assert data["phone_number"] == "+15550100"
    assert data["custom.attr"] == 7

    bad = TraceVoiceCallRowSerializer(data={"duration_seconds": [1]})
    assert not bad.is_valid()


def test_response_serializers_publish_typed_rows():
    table = TraceObserveListResponseSerializer().fields["result"].fields["table"]
    assert isinstance(table.child, TraceListTableRowSerializer)
    results = TraceVoiceCallListResponseSerializer().fields["results"]
    assert isinstance(results.child, TraceVoiceCallRowSerializer)


def test_trace_list_response_accepts_typed_row_with_dynamic_cells():
    payload = {
        "status": True,
        "result": {
            "metadata": {"total_rows": 1},
            "table": [
                {
                    "trace_id": "t-1",
                    "start_time": "2026-01-01T00:00:00",
                    "created_at": "2026-01-01T00:00:00Z",
                    "latency": 2.0,
                    "tags": ["prod"],
                    "custom": {"a": 1},
                }
            ],
            "config": _config(),
        },
    }
    serializer = TraceObserveListResponseSerializer(data=payload)
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["result"]["table"][0]["custom"] == {"a": 1}
