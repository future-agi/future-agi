"""Regression tests for native session-ID UUID filter validation."""

from __future__ import annotations

import json
import uuid
from contextlib import nullcontext
from inspect import unwrap
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from clickhouse_driver.errors import ServerException

from tracer.serializers.trace_session import (
    TraceSessionExportQuerySerializer,
    TraceSessionGraphDataRequestSerializer,
    TraceSessionListQuerySerializer,
    TraceSessionRetrieveQuerySerializer,
)
from tracer.services.clickhouse.exact_graph_reads import (
    read_exact_session_system_graph,
)
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    UnsupportedFilterShapeError,
)
from tracer.services.clickhouse.query_builders.session_filters import (
    build_session_id_filter_clause,
    is_native_session_id_filter,
    parse_session_id_uuid,
)
from tracer.services.clickhouse.query_builders.session_time_series import (
    SessionTimeSeriesQueryBuilder,
)
from tracer.services.clickhouse.v2.query_builders.session_list import (
    SessionListQueryBuilderV2,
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
    ("filter_op", "expected_sql_op"),
    [("in", "IN"), ("equals", "IN"), ("not_in", "NOT IN"), ("not_equals", "NOT IN")],
)
def test_build_session_id_filter_clause_accepts_valid_uuids_and_normalizes_case(
    column_id,
    filter_op,
    expected_sql_op,
):
    params: dict = {}
    raw_value = (
        [VALID_SESSION_UUID.upper(), uuid.UUID(SECOND_SESSION_UUID)]
        if filter_op in {"in", "not_in"}
        else VALID_SESSION_UUID.upper()
    )
    clause = build_session_id_filter_clause(
        [
            _session_filter(
                column_id=column_id,
                filter_op=filter_op,
                filter_value=raw_value,
            )
        ],
        params,
        session_col="trace_session_id",
        param_prefix="sess_",
    )

    assert clause == f"trace_session_id {expected_sql_op} %(sess_1)s"
    expected_tuple = (
        (VALID_SESSION_UUID, SECOND_SESSION_UUID)
        if filter_op in {"in", "not_in"}
        else (VALID_SESSION_UUID,)
    )
    assert params == {"sess_1": expected_tuple}


def test_build_session_id_filter_clause_preserves_null_empty_and_raw_attribute():
    params: dict = {}
    assert (
        build_session_id_filter_clause(
            [_session_filter(filter_op="is_null", filter_value=None)],
            params,
            session_col="trace_session_id",
            param_prefix="sess_",
        )
        == "0 = 1"
    )
    assert (
        build_session_id_filter_clause(
            [_session_filter(filter_op="is_not_null", filter_value=BAD_SESSION_LABEL)],
            params,
            session_col="trace_session_id",
            param_prefix="sess_",
        )
        == "1 = 1"
    )
    assert (
        build_session_id_filter_clause(
            [_session_filter(filter_op="in", filter_value=[])],
            params,
            session_col="trace_session_id",
            param_prefix="sess_",
        )
        == "0 = 1"
    )
    assert (
        build_session_id_filter_clause(
            [_session_filter(filter_op="not_in", filter_value=[])],
            params,
            session_col="trace_session_id",
            param_prefix="sess_",
        )
        == "1 = 1"
    )
    raw_attribute_filter = _session_filter(
        column_id="session_id",
        filter_op="in",
        filter_value=[BAD_SESSION_LABEL],
        col_type="SPAN_ATTRIBUTE",
    )
    assert is_native_session_id_filter(raw_attribute_filter) is False
    assert (
        build_session_id_filter_clause(
            [raw_attribute_filter],
            params,
            session_col="trace_session_id",
            param_prefix="sess_",
        )
        == ""
    )
    assert params == {}


@pytest.mark.parametrize("column_id", ["session_id", "session", "trace_session_id"])
@pytest.mark.parametrize(
    ("filter_op", "filter_value", "col_type"),
    [
        ("in", [BAD_SESSION_LABEL], "SYSTEM_METRIC"),
        ("in", [BAD_SESSION_LABEL], None),
        ("in", [VALID_SESSION_UUID, BAD_SESSION_LABEL], "SYSTEM_METRIC"),
        ("not_in", [BAD_SESSION_LABEL], "SYSTEM_METRIC"),
        ("equals", BAD_SESSION_LABEL, "SYSTEM_METRIC"),
        ("in", ["   "], "SYSTEM_METRIC"),
        ("in", [123], "SYSTEM_METRIC"),
        ("in", [False], "SYSTEM_METRIC"),
        ("in", [0], "SYSTEM_METRIC"),
    ],
)
def test_build_session_id_filter_clause_rejects_non_uuid_values(
    column_id,
    filter_op,
    filter_value,
    col_type,
):
    params: dict = {}
    with pytest.raises(UnsupportedFilterShapeError, match="valid UUID"):
        build_session_id_filter_clause(
            [
                _session_filter(
                    column_id=column_id,
                    filter_op=filter_op,
                    filter_value=filter_value,
                    col_type=col_type,
                )
            ],
            params,
            session_col="trace_session_id",
            param_prefix="sess_",
        )
    assert params == {}


def test_parse_session_id_uuid_accepts_canonical_and_rejects_non_canonical():
    assert parse_session_id_uuid(VALID_SESSION_UUID.upper()) == VALID_SESSION_UUID
    assert parse_session_id_uuid(f"  {VALID_SESSION_UUID}  ") == VALID_SESSION_UUID
    assert parse_session_id_uuid(uuid.UUID(VALID_SESSION_UUID)) == VALID_SESSION_UUID

    for invalid_value in (
        BAD_SESSION_LABEL,
        VALID_SESSION_UUID.replace("-", ""),
        "",
        "   ",
        None,
        42,
    ):
        with pytest.raises(UnsupportedFilterShapeError):
            parse_session_id_uuid(invalid_value)


def test_session_query_builders_reject_non_uuid_session_id_filter():
    bad_filters = [
        _time_filter(),
        _session_filter(
            column_id="session_id",
            filter_op="in",
            filter_value=[BAD_SESSION_LABEL],
        ),
    ]

    list_builder = SessionListQueryBuilderV2(
        project_id=PROJECT_ID,
        filters=bad_filters,
    )
    with pytest.raises(UnsupportedFilterShapeError):
        list_builder.build()

    series_builder = SessionTimeSeriesQueryBuilder(
        project_id=PROJECT_ID,
        filters=bad_filters,
    )
    with pytest.raises(UnsupportedFilterShapeError):
        series_builder.build()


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


def test_session_graph_view_returns_400_instead_of_500_for_non_uuid_session_id(
    monkeypatch,
):
    from tracer.views import trace_session as session_view

    analytics = MagicMock()
    analytics.supports_per_query_read_settings = True
    analytics.execute_ch_query.side_effect = ServerException(
        f"Cannot parse string '{BAD_SESSION_LABEL}' as UUID",
        code=376,
    )
    project_scope = MagicMock()
    project_scope.get.return_value = SimpleNamespace(
        trace_type="observe",
        organization_id=ORGANIZATION_ID,
        workspace_id=WORKSPACE_ID,
    )
    monkeypatch.setattr(
        session_view,
        "_project_queryset_for_request",
        lambda _request: project_scope,
    )
    monkeypatch.setattr(
        session_view,
        "graph_action_postgres_budget",
        lambda _deadline: nullcontext(),
    )
    monkeypatch.setattr(session_view, "V2AnalyticsQueryService", lambda: analytics)
    monkeypatch.setattr(
        session_view,
        "fetch_session_graph_ch",
        lambda *, analytics, project_id, filters, interval, req_data_config, **_kw: (
            read_exact_session_system_graph(
                analytics=analytics,
                project_id=project_id,
                filters=filters,
                interval=interval,
                metric_id=req_data_config["id"],
            )
        ),
    )

    request = SimpleNamespace(
        validated_query_data={"refresh": False},
        validated_data={
            "project_id": PROJECT_ID,
            "filters": [
                _time_filter(),
                _session_filter(
                    column_id="session_id",
                    filter_op="in",
                    filter_value=[BAD_SESSION_LABEL],
                ),
            ],
            "interval": "day",
            "req_data_config": {"id": "latency", "type": "SYSTEM_METRIC"},
        },
        workspace=SimpleNamespace(id=WORKSPACE_ID),
    )
    view = session_view.TraceSessionView()
    view.request = request

    response = unwrap(session_view.TraceSessionView.get_session_graph_data)(
        view, request
    )

    assert response.status_code == 400
    assert "filter configuration is invalid" in str(response.data)
    analytics.execute_ch_query.assert_not_called()


def test_session_list_view_returns_400_instead_of_500_for_non_uuid_session_id(
    monkeypatch,
):
    from tracer.views import trace_session as session_view

    project_scope = MagicMock()
    project_scope.get.return_value = SimpleNamespace(source="api")
    monkeypatch.setattr(
        session_view,
        "_project_queryset_for_request",
        lambda _request: project_scope,
    )
    monkeypatch.setattr(
        session_view.TraceSessionView,
        "_build_bookmark_filter",
        lambda *_args, **_kwargs: None,
    )

    def _run_session_list_builder(
        _self,
        _request,
        project_id,
        _project,
        _analytics,
        validated_data,
        **_kwargs,
    ):
        SessionListQueryBuilderV2(
            project_id=project_id,
            filters=validated_data.get("filters", []),
        ).build()
        raise ServerException(
            f"Cannot parse string '{BAD_SESSION_LABEL}' as UUID",
            code=376,
        )

    monkeypatch.setattr(
        session_view.TraceSessionView,
        "_list_sessions_clickhouse",
        _run_session_list_builder,
    )

    organization = object()
    request = SimpleNamespace(
        validated_query_data={
            "project_id": PROJECT_ID,
            "filters": [
                _time_filter(),
                _session_filter(
                    column_id="session_id",
                    filter_op="in",
                    filter_value=[BAD_SESSION_LABEL],
                ),
            ],
            "page_number": 0,
            "page_size": 25,
        },
        organization=organization,
        user=SimpleNamespace(organization=organization),
    )
    view = session_view.TraceSessionView()
    view.request = request

    response = unwrap(session_view.TraceSessionView.list_sessions)(view, request)

    assert response.status_code == 400
    assert "filter configuration is invalid" in str(response.data)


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
