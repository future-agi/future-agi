import json
from datetime import UTC, datetime

import pytest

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


def test_trace_row_accepts_every_tags_shape_the_list_returns():
    # Saved tags off: the stored JSON text as read. Saved tags on: a parsed
    # list whose items may be strings, {name, color} objects or ingested
    # numbers. None of these may fail the row.
    for tags in (
        '["a"]',
        "[]",
        [],
        ["a", "b"],
        ["a", {"name": "b", "color": "#abc"}],
        [1, "x"],
        None,
    ):
        valid = TraceListTableRowSerializer(data={"trace_id": "t-1", "tags": tags})
        assert valid.is_valid(), (tags, valid.errors)
        assert valid.validated_data["tags"] == tags
        assert TraceListTableRowSerializer({"tags": tags}).data["tags"] == tags


def test_trace_row_check_accepts_a_datetime_start_time():
    # The list view puts the ClickHouse datetime in the row as it is; the JSON
    # renderer writes it as ISO 8601 text.
    for start in (datetime(2026, 1, 1), datetime(2026, 1, 1, tzinfo=UTC)):
        valid = TraceListTableRowSerializer(
            data={"trace_id": "t-1", "start_time": start}
        )
        assert valid.is_valid(), valid.errors
        assert valid.validated_data["start_time"].startswith("2026-01-01T00:00:00")
    aware = TraceListTableRowSerializer(
        {"start_time": datetime(2026, 1, 1, tzinfo=UTC)}
    ).data
    assert aware["start_time"] == "2026-01-01T00:00:00Z"

    bad = TraceListTableRowSerializer(data={"start_time": {"wrong": "shape"}})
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


@pytest.mark.parametrize(
    ("trace_tags", "expected_tags"),
    [('["hot"]', ["hot"]), ("[]", [])],
)
def test_voice_call_list_rows_parse_hydrated_tags(
    monkeypatch, trace_tags, expected_tags
):
    import uuid
    from types import SimpleNamespace
    from unittest import mock

    from tracer.selectors.trace_filter_reads import BoundedFilterPage
    from tracer.services.clickhouse.query_service import QueryResult
    from tracer.tests.test_trace_root_physical_replay import complete_root_row
    from tracer.views.trace import TraceView

    monkeypatch.setattr(
        "simulate.utils.recording_visibility.organization_has_calls",
        lambda organization, memo=None: organization is None,
    )

    project_id = str(uuid.uuid4())
    trace_id = str(uuid.uuid4())
    started = datetime(2026, 8, 15, 12, 0, 0, tzinfo=UTC)
    ended = datetime(2026, 8, 15, 12, 0, 42, tzinfo=UTC)
    root_row = complete_root_row(
        {
            "project_id": project_id,
            "trace_id": trace_id,
            "span_id": "root-voice-1",
            "start_time": started,
            "end_time": ended,
            "provider": "vapi",
        },
        project_id=project_id,
    )
    bounded_page = BoundedFilterPage(
        rows=[root_row],
        has_more=False,
        complete=True,
        status="complete",
        error_code=None,
        total_rows_lower_bound=1,
        elapsed_ms=1.0,
        query_count=1,
        rows_returned=1,
        result_payload_bytes=1,
        attempts=(),
    )
    content_result = QueryResult(
        data=[
            complete_root_row(
                {
                    "project_id": project_id,
                    "trace_id": trace_id,
                    "span_id": "root-voice-1",
                    "start_time": started,
                    "span_attributes": json.dumps(
                        {
                            "phone_number": 12345,
                            "customer_name": 67890,
                            "call_summary": 999,
                            "ended_at": 1700000000,
                            "custom_voice_attr": "kept",
                        }
                    ),
                    "attrs_string": {},
                    "attrs_number": {},
                    "attrs_bool": {},
                    "provider": "vapi",
                    "trace_tags": trace_tags,
                },
                project_id=project_id,
            )
        ],
        row_count=1,
        backend_used="clickhouse",
        query_time_ms=1.0,
    )
    view = TraceView.__new__(TraceView)
    analytics = mock.MagicMock()
    analytics.execute_ch_query.return_value = content_result
    org = SimpleNamespace(id=uuid.uuid4())
    request = SimpleNamespace(
        query_params={},
        organization=org,
        user=SimpleNamespace(organization=org),
    )

    with (
        mock.patch(
            "tracer.views.trace.get_project_eval_configs", return_value=([], [])
        ),
        mock.patch(
            "tracer.views.trace.get_annotation_labels_for_project", return_value=[]
        ),
        mock.patch(
            "tracer.views.trace._build_annotation_map_from_scores", return_value={}
        ),
        mock.patch(
            "tracer.selectors.trace_filter_reads.read_bounded_filter_page",
            return_value=bounded_page,
        ),
    ):
        response = view._list_voice_calls_clickhouse(
            request,
            project_id=project_id,
            validated_data={
                "filters": [],
                "page": 1,
                "page_size": 25,
            },
            remove_simulation_calls=False,
            analytics=analytics,
        )

    assert response.status_code == 200
    row = response.data["results"][0]
    for core_key in ("phone_number", "customer_name", "call_summary", "ended_at"):
        assert core_key not in row
    assert row["custom_voice_attr"] == "kept"
    assert row["tags"] == expected_tags

    wire = json.loads(json.dumps(response.data, default=str))
    serializer = TraceVoiceCallListResponseSerializer(data=wire)
    assert serializer.is_valid(), serializer.errors
