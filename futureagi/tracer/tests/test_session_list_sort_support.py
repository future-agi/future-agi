"""Session-list sorts the backend cannot serve are refused, never a retry 503."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest import mock

import pytest

from tracer.serializers.trace import TraceObserveColumnConfigSerializer
from tracer.serializers.trace_session import (
    TraceSessionExportQuerySerializer,
    TraceSessionListQuerySerializer,
)
from tracer.services.clickhouse.query_builders.session_list import (
    SessionListQueryBuilder,
)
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
def test_candidate_order_clause_rejects_unknown_column_with_value_error():
    builder = SessionListQueryBuilder(
        project_id=str(uuid.uuid4()),
        sort_params=[{"column_id": "user_id", "direction": "asc"}],
    )

    with pytest.raises(ValueError, match="unsupported session sort column"):
        builder._candidate_order_clause()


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


def _view_and_request():
    from tracer.views.trace_session import TraceSessionView

    view = TraceSessionView.__new__(TraceSessionView)
    view._gm = SimpleNamespace(
        success_response=lambda payload: ("ok", payload),
        custom_error_response=lambda status, message, code: (
            "error",
            status,
            message,
            code,
        ),
        bad_request=lambda message: ("bad_request", message),
    )
    organization = SimpleNamespace(id=uuid.uuid4())
    request = SimpleNamespace(
        query_params={},
        organization=organization,
        user=SimpleNamespace(organization=organization),
    )
    return view, request


@pytest.mark.unit
def test_supported_sort_with_unservable_filter_is_a_400_not_a_retry_503():
    from tracer.views.trace_session import TraceSessionView

    view, request = _view_and_request()
    analytics = mock.MagicMock()
    has_eval_filter = {
        "column_id": "has_eval",
        "filter_config": {
            "filter_type": "boolean",
            "filter_op": "equals",
            "filter_value": True,
        },
    }

    response = TraceSessionView._list_sessions_clickhouse(
        view,
        request,
        project_id=str(uuid.uuid4()),
        project=None,
        analytics=analytics,
        validated_data={
            "filters": [has_eval_filter],
            "sort_params": [{"column_id": "duration", "direction": "asc"}],
            "page_number": 0,
            "page_size": 25,
        },
    )

    assert response == (
        "error",
        400,
        "This sort can't be combined with the current filters. Clear the sort or the filter.",
        "unsupported_sort_filter_combination",
    )
    analytics.execute_ch_query.assert_not_called()
