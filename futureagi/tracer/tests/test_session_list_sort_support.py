"""Session-list sorts the backend cannot serve are refused, never a retry 503."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from tracer.models.observation_span import EvalLogger
from tracer.serializers.trace import TraceObserveColumnConfigSerializer
from tracer.serializers.trace_session import (
    TraceSessionExportQuerySerializer,
    TraceSessionListQuerySerializer,
)
from tracer.tests._tdb_seed import seed_eval_loggers, seed_spans
from tracer.utils.helper import (
    ensure_project_session_property_identities,
    get_default_project_session_config,
)


def _sort(column_id: str, direction: str = "asc") -> str:
    return json.dumps([{"column_id": column_id, "direction": direction}])


@pytest.fixture(autouse=True)
def _organization_without_simulation_calls(monkeypatch):
    monkeypatch.setattr(
        "simulate.utils.recording_visibility.organization_has_calls",
        lambda organization, memo=None: False,
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    "column_id",
    # The last id stands for an Annotation Metrics label column.
    [
        "user_id",
        "user_id_type",
        "user_id_hash",
        "5f0c7e2a-1b3d-4c8e-9a6f-2d4b8e1c7a90",
    ],
)
@pytest.mark.parametrize(
    "serializer_cls",
    [TraceSessionListQuerySerializer, TraceSessionExportQuerySerializer],
)
def test_unsupported_session_sort_column_is_a_validation_error(
    serializer_cls, column_id
):
    serializer = serializer_cls(
        data={"project_id": str(uuid.uuid4()), "sort_params": _sort(column_id)}
    )

    assert not serializer.is_valid()
    assert "sort_params" in serializer.errors


@pytest.mark.unit
@pytest.mark.parametrize(
    "column_id",
    [
        "session_id",
        "first_message",
        "last_message",
        "start_time",
        "end_time",
        "duration",
        "total_cost",
        "total_tokens",
        "total_traces_count",
    ],
)
def test_supported_session_sort_column_validates(column_id):
    serializer = TraceSessionListQuerySerializer(
        data={"sort_params": _sort(column_id, "desc")}
    )

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["sort_params"] == [
        {"column_id": column_id, "direction": "desc"}
    ]


@pytest.mark.unit
def test_session_column_config_flags_each_column_by_backend_sort_support():
    label_id = str(uuid.uuid4())
    config = ensure_project_session_property_identities(
        [
            *get_default_project_session_config(),
            {
                "id": label_id,
                "name": "Quality",
                "is_visible": True,
                "group_by": "Annotation Metrics",
            },
        ]
    )
    sortable = {item["id"]: item["sortable"] for item in config}

    for column_id in (
        "session_id",
        "first_message",
        "last_message",
        "duration",
        "total_cost",
        "total_traces_count",
        "start_time",
        "end_time",
        "total_tokens",
    ):
        assert sortable[column_id] is True, column_id
    for column_id in ("user_id", "user_id_type", "user_id_hash", label_id):
        assert sortable[column_id] is False, column_id
    TraceObserveColumnConfigSerializer(data=config, many=True).is_valid(
        raise_exception=True
    )


@pytest.mark.unit
def test_session_column_config_flag_is_not_persisted_on_the_input():
    saved = [{"id": "duration", "name": "Duration", "is_visible": True}]

    ensure_project_session_property_identities(saved)

    assert "sortable" not in saved[0]


@pytest.mark.django_db
@pytest.mark.parametrize("direction", ["asc", "desc"])
def test_a_sort_and_an_eval_filter_hold_together(
    auth_client, project, custom_eval_config, direction
):
    start = datetime(2026, 12, 1, 9, tzinfo=UTC)
    sessions = [str(uuid.uuid4()) for _ in range(3)]
    traces = [str(uuid.uuid4()) for _ in range(3)]
    # In the order of their durations: 2, 1 and 0 minutes and one second.
    seed_spans(
        {
            "project_id": str(project.id),
            "trace_id": traces[n],
            "id": f"{traces[n]}-root",
            "trace_session_id": sessions[n],
            "name": "root",
            "observation_type": "chain",
            "status": "OK",
            "start_time": start,
            "end_time": start + timedelta(minutes=2 - n, seconds=1),
        }
        for n in range(3)
    )
    seed_eval_loggers(
        EvalLogger(
            trace_id=trace,
            observation_span_id=f"{trace}-root",
            custom_eval_config_id=custom_eval_config.id,
            output_bool=True,
        )
        for trace in traces[:2]
    )

    def item(column, kind, op, value):
        config = {"filter_type": kind, "filter_op": op, "filter_value": value}
        return {"column_id": column, "filter_config": config}

    window = [
        (start - timedelta(hours=1)).isoformat(),
        (start + timedelta(hours=1)).isoformat(),
    ]
    response = auth_client.post(
        "/tracer/trace-session/list_sessions/",
        {
            "project_id": str(project.id),
            "filters": [
                item("created_at", "datetime", "between", window),
                item("has_eval", "boolean", "equals", True),
            ],
            "sort_params": [{"column_id": "duration", "direction": direction}],
            "page_number": 0,
            "page_size": 25,
        },
        format="json",
    )

    assert response.status_code == 200, response.content
    listed = [row["session_id"] for row in response.json()["result"]["table"]]
    kept = sessions[:2]
    assert listed == (kept if direction == "desc" else kept[::-1])
