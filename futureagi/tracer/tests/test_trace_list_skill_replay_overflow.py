"""Trace lists filtered by a skill answer the skill replay overflow as a typed
503 that asks the user to narrow the read, never as a 500."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest import mock

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError
from clickhouse_driver.errors import ServerException
from rest_framework import status

from tracer.services.clickhouse.skill_replay_errors import (
    SKILL_REPLAY_OVERFLOW_MESSAGE,
    SkillReplayBudgetExceeded,
)
from tracer.views import trace as trace_view
from tracer.views.trace import TraceView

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


@pytest.mark.parametrize("list_call", [_list_traces, _list_traces_of_session])
@pytest.mark.parametrize(
    "error", _overflow_errors(), ids=lambda exc: type(exc).__name__
)
def test_trace_list_answers_skill_replay_overflow_as_typed_503(
    monkeypatch, list_call, error
):
    response = list_call(monkeypatch, error)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.data["code"] == "runtime_read_too_large"


@pytest.mark.parametrize("list_call", [_list_traces, _list_traces_of_session])
def test_trace_list_keeps_unrelated_throw_if_as_server_error(monkeypatch, list_call):
    response = list_call(monkeypatch, _unrelated_throw_if())

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert response.data["code"] == "server_error"
