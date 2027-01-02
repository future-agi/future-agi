"""Lists filtered by a skill answer the skill replay overflow as a typed 503 that
asks the user to narrow the read, never as a 500. The span lists' cases are in
test_span_list_unavailable.py."""

from __future__ import annotations

import uuid
from inspect import unwrap
from types import SimpleNamespace
from unittest import mock

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError
from clickhouse_driver.errors import ServerException
from rest_framework import status

from tracer.services.clickhouse.skill_replay_errors import (
    SKILL_LIST_TOO_LARGE_MESSAGE,
    SKILL_REPLAY_OVERFLOW_MESSAGE,
    SkillReplayBudgetExceeded,
)
from tracer.views import trace as trace_view
from tracer.views import trace_session as session_view
from tracer.views.trace import TraceView
from tracer.views.trace_session import TraceSessionView

pytestmark = pytest.mark.unit

_THROW_IF = "(FUNCTION_THROW_IF_VALUE_IS_NON_ZERO)"


def _overflow_errors() -> list[Exception]:
    return [
        ServerException(SKILL_REPLAY_OVERFLOW_MESSAGE, code=395),
        DatabaseError(
            f"Code: 395. DB::Exception: {SKILL_REPLAY_OVERFLOW_MESSAGE} {_THROW_IF}"
        ),
        SkillReplayBudgetExceeded(SKILL_REPLAY_OVERFLOW_MESSAGE),
    ]


def _unrelated_throw_if() -> Exception:
    return DatabaseError(f"Code: 395. DB::Exception: a different throwIf {_THROW_IF}")


def _list_traces(monkeypatch, error: Exception):
    project_versions = mock.MagicMock()
    project_versions.filter.return_value.first.return_value = object()
    monkeypatch.setattr(
        trace_view,
        "_project_version_queryset_for_request",
        lambda _request: project_versions,
    )
    monkeypatch.setattr(trace_view, "V2AnalyticsQueryService", mock.MagicMock)

    def list_clickhouse(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(TraceView, "_list_traces_clickhouse", list_clickhouse)
    request = SimpleNamespace(
        query_params={},
        validated_query_data={"project_version_id": str(uuid.uuid4()), "filters": []},
    )
    return TraceView.list_traces.__wrapped__(TraceView(), request)


def _list_traces_of_session(monkeypatch, error: Exception):
    projects = mock.MagicMock()
    projects.filter.return_value.first.return_value = SimpleNamespace(
        trace_type="observe"
    )
    monkeypatch.setattr(
        trace_view, "_project_queryset_for_request", lambda _request: projects
    )
    monkeypatch.setattr(trace_view, "V2AnalyticsQueryService", mock.MagicMock)

    def list_clickhouse(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(
        TraceView, "_list_traces_of_session_clickhouse", list_clickhouse
    )
    request = SimpleNamespace(
        query_params={},
        organization=SimpleNamespace(id=uuid.uuid4()),
        workspace=None,
        user=SimpleNamespace(id="user-1"),
        validated_query_data={
            "project_id": str(uuid.uuid4()),
            "filters": [],
            "page_number": 0,
            "page_size": 10,
        },
    )
    return TraceView.list_traces_of_session.__wrapped__(TraceView(), request)


def _list_voice_calls(monkeypatch, error: Exception):
    projects = mock.MagicMock()
    projects.filter.return_value.first.return_value = object()
    monkeypatch.setattr(
        trace_view, "request_project_queryset", lambda _request, **_kwargs: projects
    )
    monkeypatch.setattr(trace_view, "V2AnalyticsQueryService", mock.MagicMock)

    def list_clickhouse(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(TraceView, "_list_voice_calls_clickhouse", list_clickhouse)
    request = SimpleNamespace(
        query_params={},
        organization=SimpleNamespace(id=uuid.uuid4()),
        workspace=None,
        user=SimpleNamespace(id="user-1"),
        validated_query_data={"project_id": str(uuid.uuid4()), "filters": []},
    )
    return TraceView.list_voice_calls.__wrapped__(TraceView(), request)


def _list_sessions(monkeypatch, error: Exception):
    projects = mock.MagicMock()
    projects.get.return_value = SimpleNamespace(source="observe")
    monkeypatch.setattr(
        session_view, "_project_queryset_for_request", lambda _request: projects
    )
    monkeypatch.setattr(session_view, "V2AnalyticsQueryService", mock.MagicMock)
    monkeypatch.setattr(
        TraceSessionView, "_build_bookmark_filter", lambda *_args, **_kwargs: None
    )

    def list_clickhouse(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(TraceSessionView, "_list_sessions_clickhouse", list_clickhouse)
    organization = SimpleNamespace(id=uuid.uuid4())
    request = SimpleNamespace(
        query_params={},
        organization=organization,
        user=SimpleNamespace(id="user-1", organization=organization),
        validated_query_data={
            "project_id": str(uuid.uuid4()),
            "filters": [],
            "page_number": 0,
            "page_size": 10,
        },
    )
    view = TraceSessionView()
    view.request = request
    return unwrap(TraceSessionView.list_sessions)(view, request)


_LISTS = [_list_traces, _list_traces_of_session, _list_voice_calls, _list_sessions]


@pytest.mark.parametrize("list_call", _LISTS)
@pytest.mark.parametrize(
    "error", _overflow_errors(), ids=lambda exc: type(exc).__name__
)
def test_trace_list_answers_skill_replay_overflow_as_typed_503(
    monkeypatch, list_call, error
):
    response = list_call(monkeypatch, error)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.data["code"] == "runtime_read_too_large"
    assert response.data["result"] == SKILL_LIST_TOO_LARGE_MESSAGE


@pytest.mark.parametrize("list_call", _LISTS)
def test_trace_list_keeps_unrelated_throw_if_as_server_error(monkeypatch, list_call):
    response = list_call(monkeypatch, _unrelated_throw_if())

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert response.data["code"] == "server_error"
