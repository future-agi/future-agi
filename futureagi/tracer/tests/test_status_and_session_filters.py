"""Regression tests for Trace Explorer Status and Session filters (TH-16840, TH-16841)."""

from __future__ import annotations

from datetime import datetime, timedelta
from inspect import unwrap
from types import SimpleNamespace
from unittest import mock

import pytest
from django import db as django_db

from tracer.models.trace_session import TraceSessionOverlay
from tracer.services.trajectdb.trace_session_dict_reader import (
    resolve_session_filter_values,
)
from tracer.services.postgres_read_policy import ApplicationPostgresReadError
from tracer.tests.test_postgres_application_read_policy import FakePostgres

PROJECT_ID = "11111111-1111-4111-8111-111111111111"
SESSION_UUID = "08cf98ec-fee1-5a21-bd18-fd4bc300cf39"
OLD_STRADDLER_UUID = "22222222-2222-4222-8222-222222222222"
NEW_STRADDLER_UUID = "33333333-3333-4333-8333-333333333333"
OVERLAY_UUID = "44444444-4444-4444-8444-444444444444"

END = datetime(2026, 8, 12, 12, 0)
START_30D = END - timedelta(days=30)
START_4M = END - timedelta(minutes=4)


def _time_filter(start: datetime = START_30D, end: datetime = END) -> dict:
    return {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [start.isoformat(), end.isoformat()],
        },
    }


def _status_filter(
    value: object = "OK",
    *,
    operation: str = "equals",
    col_type: str = "SYSTEM_METRIC",
) -> dict:
    config: dict[str, object] = {
        "filter_type": "text",
        "filter_op": operation,
        "filter_value": value,
    }
    if col_type:
        config["col_type"] = col_type
    return {"column_id": "status", "filter_config": config}


def _attribute_filter(
    key: str,
    value: object,
    *,
    operation: str = "equals",
    filter_type: str = "text",
) -> dict:
    return {
        "column_id": key,
        "filter_config": {
            "col_type": "SPAN_ATTRIBUTE",
            "filter_type": filter_type,
            "filter_op": operation,
            "filter_value": value,
        },
    }


def _session_filter(
    value: object,
    *,
    column_id: str = "session",
    operation: str = "in",
    col_type: str = "SYSTEM_METRIC",
    property_id: str | None = None,
) -> dict:
    config: dict[str, object] = {
        "filter_type": "text",
        "filter_op": operation,
        "filter_value": value,
    }
    if col_type:
        config["col_type"] = col_type
    item: dict[str, object] = {"column_id": column_id, "filter_config": config}
    if property_id is not None:
        item["property_id"] = property_id
    return item


def _patch_overlay_rows(
    monkeypatch,
    rows: list[str],
    *,
    pg: FakePostgres | None = None,
):
    fake_pg = pg or FakePostgres(outer=True)
    captured_queries: list[object] = []

    class OverlayQueryset:
        def filter(self, *args, **kwargs):
            captured_queries.append((args, kwargs))
            return self

        def values_list(self, field_name, *, flat=False):
            assert field_name == "trace_session_id"
            assert flat is True
            fake_pg.execute("SELECT overlay")
            return list(rows)

    class OverlayManager:
        def filter(self, *args, **kwargs):
            captured_queries.append((args, kwargs))
            return OverlayQueryset()

    monkeypatch.setattr(TraceSessionOverlay, "objects", OverlayManager())
    monkeypatch.setattr(django_db, "connection", fake_pg)
    monkeypatch.setattr(django_db.transaction, "atomic", fake_pg.atomic)
    return captured_queries, fake_pg


# ---------------------------------------------------------------------------
# TH-16840: Trace Status filter must evaluate on the canonical root span
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# TH-16841: Session filter translates external names, overlays, and remaps
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_resolve_session_filter_values_noop_without_native_session_filter(
    monkeypatch,
) -> None:
    analytics = mock.Mock()
    analytics.run.side_effect = AssertionError(
        "ClickHouse must not run when no native session filter is present"
    )
    monkeypatch.setattr(
        TraceSessionOverlay,
        "objects",
        mock.Mock(
            filter=mock.Mock(
                side_effect=AssertionError(
                    "PostgreSQL must not run when no native session filter is present"
                )
            )
        ),
    )

    filters = [
        _time_filter(),
        _status_filter("OK"),
        _session_filter(None, operation="is_null"),
        _session_filter(None, operation="is_not_null"),
        _session_filter(["sess-attr"], col_type="SPAN_ATTRIBUTE"),
        _session_filter(
            ["sess-attr"],
            col_type="",
            property_id="custom_attribute:session",
        ),
    ]

    result = resolve_session_filter_values(
        filters,
        project_ids=[PROJECT_ID],
        analytics=analytics,
    )
    assert result == filters


@pytest.mark.unit
def test_session_filter_pg_unavailable_returns_503_on_list_and_graph_views() -> None:
    from tracer.views import observation_span as span_view_module
    from tracer.views import trace as trace_view_module

    filters = [_time_filter(START_4M, END), _session_filter(["sess-custom-rag-1"])]
    org = SimpleNamespace(id="org-a")

    trace_project_scope = mock.MagicMock()
    trace_project_scope.filter.return_value.first.return_value = SimpleNamespace(
        id=PROJECT_ID,
        trace_type="observe",
        organization_id="org-a",
    )
    list_request = SimpleNamespace(
        organization=org,
        workspace=SimpleNamespace(id="ws-a"),
        user=SimpleNamespace(id="user-a", organization=org),
        query_params={},
        validated_query_data={
            "project_id": PROJECT_ID,
            "filters": list(filters),
            "page_number": 0,
            "page_size": 25,
        },
    )
    trace_view = trace_view_module.TraceView()
    trace_view.request = list_request
    with (
        mock.patch.object(
            trace_view_module,
            "_project_queryset_for_request",
            return_value=trace_project_scope,
        ),
        mock.patch.object(
            trace_view_module,
            "_get_request_organization",
            return_value=org,
        ),
        mock.patch.object(
            trace_view_module,
            "TraceViewQueryService",
            return_value=mock.MagicMock(),
        ),
        mock.patch.object(
            trace_view_module,
            "resolve_session_filter_values",
            side_effect=ApplicationPostgresReadError("pg unavailable"),
        ),
    ):
        trace_list_response = unwrap(
            trace_view_module.TraceView.list_traces_of_session
        )(trace_view, list_request)
    assert trace_list_response.status_code == 503

    span_view = span_view_module.ObservationSpanView()
    span_view.request = list_request
    with (
        mock.patch.object(
            span_view_module.Project.objects,
            "get",
            return_value=SimpleNamespace(id=PROJECT_ID),
        ),
        mock.patch.object(
            span_view_module,
            "_project_workspace_scope_q",
            return_value=mock.MagicMock(),
        ),
        mock.patch.object(
            span_view_module,
            "_get_request_organization",
            return_value=org,
        ),
        mock.patch.object(
            span_view_module,
            "TraceViewQueryService",
            return_value=mock.MagicMock(),
        ),
        mock.patch.object(
            span_view_module,
            "resolve_session_filter_values",
            side_effect=ApplicationPostgresReadError("pg unavailable"),
        ),
    ):
        span_list_response = unwrap(
            span_view_module.ObservationSpanView.list_spans_observe
        )(span_view, list_request)
    assert span_list_response.status_code == 503
