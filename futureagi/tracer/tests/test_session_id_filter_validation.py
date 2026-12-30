"""Regression tests for native session-ID UUID filter validation."""

from __future__ import annotations

import json

import pytest

from tracer.serializers.trace_session import (
    TraceSessionExportQuerySerializer,
    TraceSessionGraphDataRequestSerializer,
    TraceSessionListQuerySerializer,
    TraceSessionRetrieveQuerySerializer,
)

pytestmark = pytest.mark.unit

PROJECT_ID = "11111111-1111-4111-8111-111111111111"
ORGANIZATION_ID = "22222222-2222-4222-8222-222222222222"
WORKSPACE_ID = "33333333-3333-4333-8333-333333333333"
VALID_SESSION_UUID = "08cf98ec-fee1-5a21-bd18-fd4bc300cf39"
SECOND_SESSION_UUID = "99999999-9999-4999-8999-999999999999"
BAD_SESSION_LABEL = "sess-custom-rag-1"


def _time_filter() -> dict:
    return {
        "column_id": "created_at",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [
                "2026-12-28T00:00:00Z",
                "2026-12-30T00:00:00Z",
            ],
        },
    }


def _session_filter(
    *,
    column_id: str = "session_id",
    filter_op: str = "in",
    filter_value: object = None,
    col_type: str | None = "SYSTEM_METRIC",
) -> dict:
    filter_config: dict = {
        "filter_type": "text",
        "filter_op": filter_op,
    }
    if filter_op not in {"is_null", "is_not_null"} or filter_value is not None:
        filter_config["filter_value"] = filter_value
    if col_type is not None:
        filter_config["col_type"] = col_type
    return {
        "column_id": column_id,
        "filter_config": filter_config,
    }


@pytest.mark.parametrize("column_id", ["session_id", "session", "trace_session_id"])
@pytest.mark.parametrize(
    ("filter_op", "filter_value", "col_type"),
    [
        ("in", [BAD_SESSION_LABEL], "SYSTEM_METRIC"),
        ("in", [BAD_SESSION_LABEL], None),
        ("in", [VALID_SESSION_UUID, BAD_SESSION_LABEL], "SYSTEM_METRIC"),
        ("not_in", [BAD_SESSION_LABEL], "SYSTEM_METRIC"),
        ("equals", BAD_SESSION_LABEL, "SYSTEM_METRIC"),
        ("equals", "", "SYSTEM_METRIC"),
    ],
)
def test_session_serializers_reject_non_uuid_session_id_filters(
    column_id,
    filter_op,
    filter_value,
    col_type,
):
    bad_filter = _session_filter(
        column_id=column_id,
        filter_op=filter_op,
        filter_value=filter_value,
        col_type=col_type,
    )
    filters = [_time_filter(), bad_filter]
    serializers = (
        TraceSessionGraphDataRequestSerializer(
            data={
                "project_id": PROJECT_ID,
                "filters": filters,
                "req_data_config": {"id": "latency", "type": "SYSTEM_METRIC"},
            }
        ),
        TraceSessionListQuerySerializer(
            data={
                "project_id": PROJECT_ID,
                "filters": json.dumps(filters),
            }
        ),
        TraceSessionRetrieveQuerySerializer(data={"filters": json.dumps(filters)}),
        TraceSessionExportQuerySerializer(
            data={
                "project_id": PROJECT_ID,
                "filters": json.dumps(filters),
            }
        ),
    )

    for serializer in serializers:
        assert not serializer.is_valid()
        assert "filters" in serializer.errors


def test_session_serializers_accept_valid_null_and_span_attribute_session_filters():
    comma_joined = f"{VALID_SESSION_UUID.upper()}, {SECOND_SESSION_UUID.upper()}"
    filters = [
        _time_filter(),
        _session_filter(
            column_id="session_id",
            filter_op="in",
            filter_value=[comma_joined],
            col_type="SYSTEM_METRIC",
        ),
        _session_filter(
            column_id="session_id",
            filter_op="is_not_null",
            filter_value=None,
            col_type="SYSTEM_METRIC",
        ),
        _session_filter(
            column_id="session_id",
            filter_op="in",
            filter_value=[BAD_SESSION_LABEL],
            col_type="SPAN_ATTRIBUTE",
        ),
    ]

    graph_serializer = TraceSessionGraphDataRequestSerializer(
        data={
            "project_id": PROJECT_ID,
            "filters": filters,
            "req_data_config": {"id": "latency", "type": "SYSTEM_METRIC"},
        }
    )
    list_serializer = TraceSessionListQuerySerializer(
        data={
            "project_id": PROJECT_ID,
            "filters": json.dumps(filters),
        }
    )

    assert graph_serializer.is_valid(), graph_serializer.errors
    assert list_serializer.is_valid(), list_serializer.errors
    for validated_filters in (
        graph_serializer.validated_data["filters"],
        list_serializer.validated_data["filters"],
    ):
        assert validated_filters[1]["filter_config"]["filter_value"] == [
            VALID_SESSION_UUID,
            SECOND_SESSION_UUID,
        ]
        assert validated_filters[3]["filter_config"]["filter_value"] == [
            BAD_SESSION_LABEL
        ]


def test_multi_unit_serializers_preserve_users_unsupported_filter_error_and_reject_bad_session_uuid():
    from tracer.serializers.observe_filters import ObserveFilterCountRequestSerializer
    from tracer.views.instant_eval_scale import InstantEvalScopeSerializer

    bad_session_filter = _session_filter(
        column_id="session_id",
        filter_op="equals",
        filter_value=BAD_SESSION_LABEL,
    )
    for serializer_cls in (
        InstantEvalScopeSerializer,
        ObserveFilterCountRequestSerializer,
    ):
        users_serializer = serializer_cls(
            data={
                "project_id": PROJECT_ID,
                "unit": "users",
                "filters": [_time_filter(), bad_session_filter],
            }
        )
        assert not users_serializer.is_valid()
        assert (
            str(users_serializer.errors["non_field_errors"][0])
            == 'The Users view can\'t filter on "session_id".'
        )

        sessions_serializer = serializer_cls(
            data={
                "project_id": PROJECT_ID,
                "unit": "sessions",
                "filters": [_time_filter(), bad_session_filter],
            }
        )
        assert not sessions_serializer.is_valid()
        assert (
            str(sessions_serializer.errors["filters"][1][0])
            == "Session ID filter values must be valid UUIDs."
        )

    from rest_framework import serializers as drf_serializers

    from tracer.views import insights as insights_view

    scope = {"filters": [_time_filter(), bad_session_filter]}
    assert insights_view._scope_filters(scope, unit="users")[1]["column_id"] == (
        "session_id"
    )
    with pytest.raises(
        drf_serializers.ValidationError,
        match="Session ID filter values must be valid UUIDs.",
    ):
        insights_view._scope_filters(scope, unit="sessions")
