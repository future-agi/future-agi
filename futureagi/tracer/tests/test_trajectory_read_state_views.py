"""List views and the trajectory read state: a partial schema with items is a
503 on the project-version trace list, and the session list selects,
builds and hydrates its page under the one state it first read."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest import mock

import pytest

from tracer.services.clickhouse.v2 import trajectory_hydration
from tracer.services.clickhouse.v2.trajectory_hydration import (
    TrajectoryHydrationUnavailable,
    TrajectoryReadState,
)
from tracer.tests.trajectory_read_state_support import install_default_schema_probe

pytestmark = pytest.mark.unit

READY = TrajectoryReadState.READY
NOT_READY = TrajectoryReadState.NOT_READY


@pytest.fixture(autouse=True)
def _fresh_read_state(settings):
    settings.FI_TRAJECTORY_STORE_READ_ENABLED = None
    settings.FI_TRAJECTORY_HYDRATION_KILL = False
    settings.FI_TRAJECTORY_READ_PROBE_CLUSTER = ""
    trajectory_hydration.reset_read_state_cache()
    yield
    trajectory_hydration.reset_read_state_cache()


def test_project_version_list_answers_503_for_a_partial_schema_with_items(monkeypatch):
    from accounts.authentication import custom_exception_handler
    from tracer.views import trace as trace_view

    # Three of the six 040 pointer columns while trajectory_items holds rows.
    install_default_schema_probe(
        monkeypatch,
        columns=trajectory_hydration.TRAJECTORY_SPAN_COLUMNS[:3],
        total_rows=5,
    )
    project_scope = mock.MagicMock()
    project_scope.filter.return_value.first.return_value = object()
    monkeypatch.setattr(
        trace_view,
        "_project_version_queryset_for_request",
        lambda _request: project_scope,
    )
    monkeypatch.setattr(trace_view, "V2AnalyticsQueryService", mock.MagicMock)
    reads: list[object] = []

    def list_clickhouse(*_args, **_kwargs):
        # The content read state, resolved as _list_traces_clickhouse does.
        reads.append(trajectory_hydration.trajectory_read_state())
        return "listed"

    monkeypatch.setattr(
        trace_view.TraceView, "_list_traces_clickhouse", list_clickhouse
    )
    request = SimpleNamespace(
        query_params={},
        validated_query_data={"project_version_id": str(uuid.uuid4()), "filters": []},
    )

    # Not a 400 'Trace data could not be loaded': the global handler's 503.
    with pytest.raises(TrajectoryHydrationUnavailable) as caught:
        trace_view.TraceView.list_traces.__wrapped__(trace_view.TraceView(), request)
    assert caught.value.code == "trajectory_schema_partial_with_items"
    assert reads == []
    response = custom_exception_handler(caught.value, context={})
    assert response.status_code == 503
    assert response.headers.get("Retry-After") == "30"


def test_session_list_answers_503_for_a_partial_schema_with_items(monkeypatch):
    from accounts.authentication import custom_exception_handler
    from tracer.tests.test_session_list_bounded_view import _builder_class_mock
    from tracer.views import trace_session as session_view

    # Three of the six 040 pointer columns while trajectory_items holds rows.
    install_default_schema_probe(
        monkeypatch,
        columns=trajectory_hydration.TRAJECTORY_SPAN_COLUMNS[:3],
        total_rows=5,
    )
    project_scope = mock.MagicMock()
    project_scope.get.return_value = SimpleNamespace(source="api")
    monkeypatch.setattr(
        session_view,
        "_project_queryset_for_request",
        lambda _request: project_scope,
    )
    monkeypatch.setattr(session_view, "V2AnalyticsQueryService", mock.MagicMock)
    monkeypatch.setattr(
        session_view.TraceSessionView,
        "_build_bookmark_filter",
        lambda *_args, **_kwargs: None,
    )
    seen: list[str] = []
    builder = mock.MagicMock()
    builder.supports_candidate_first_page.return_value = True

    def candidate_page():
        # Page selection reads the state, as the real builder does.
        seen.append("selection")
        trajectory_hydration.trajectory_read_state()
        return "candidate page", {}

    builder.build_candidate_page_query.side_effect = candidate_page
    monkeypatch.setattr(
        session_view,
        "SessionListQueryBuilderV2",
        _builder_class_mock(return_value=builder),
    )
    organization = SimpleNamespace(id=uuid.uuid4())
    request = SimpleNamespace(
        query_params={},
        validated_query_data={
            "project_id": str(uuid.uuid4()),
            "filters": [],
            "page_number": 0,
            "page_size": 25,
        },
        organization=organization,
        user=SimpleNamespace(organization=organization),
    )
    view = session_view.TraceSessionView()
    view.request = request

    # Not a 500 'Session data could not be loaded': the global handler's 503.
    with pytest.raises(TrajectoryHydrationUnavailable) as caught:
        session_view.TraceSessionView.list_sessions.__wrapped__(view, request)
    assert caught.value.code == "trajectory_schema_partial_with_items"
    assert seen == ["selection"]
    builder.build_page_hydration_query.assert_not_called()
    response = custom_exception_handler(caught.value, context={})
    assert response.status_code == 503
    assert response.headers.get("Retry-After") == "30"
    assert "Session data could not be loaded" not in str(response.data)


def _flip(monkeypatch, *states):
    """``_base_read_state`` answers ``states`` in order, then the last one;
    returns the list of probes it was asked for."""
    calls: list[str] = []

    def base(probe):
        calls.append(probe.endpoint)
        return states[min(len(calls), len(states)) - 1]

    monkeypatch.setattr(trajectory_hydration, "_base_read_state", base)
    return calls


def _run_session_list(monkeypatch, seen):
    """One session page through ``_list_sessions_clickhouse`` with a stand-in
    builder whose selection and page hydration build record the read state
    they see (selection is where the builder decides whether the
    current-fact relation may answer)."""
    from tracer.tests.test_session_list_bounded_view import (
        _builder_class_mock,
        _view_and_request,
    )
    from tracer.views.trace_session import TraceSessionView

    view, request = _view_and_request()
    session_id = str(uuid.uuid4())
    start_time = datetime(2026, 7, 31, 12, 0, tzinfo=UTC)
    builder = mock.MagicMock()
    builder.supports_candidate_first_page.return_value = True

    def candidate_page():
        seen.append(("selection", trajectory_hydration.trajectory_read_state()))
        return "candidate page", {}

    def page_hydration(ids):
        assert ids == [session_id]
        seen.append(("hydration_sql", trajectory_hydration.trajectory_read_state()))
        return "page hydration", {}

    builder.build_candidate_page_query.side_effect = candidate_page
    builder.build_page_hydration_query.side_effect = page_hydration
    builder.expand_page_attribute_rows.return_value = []
    builder.format_sessions.side_effect = lambda rows, columns: [
        dict(zip(columns, row, strict=True)) for row in rows
    ]
    analytics = mock.MagicMock()

    def _execute(query, _params, **_kwargs):
        if query == "candidate page":
            return SimpleNamespace(data=[{"session_id": session_id, "total_count": 1}])
        if query == "page hydration":
            return SimpleNamespace(
                data=[
                    {
                        "session_id": session_id,
                        "session_start": start_time,
                        "session_end": start_time,
                        "duration": 0,
                        "total_cost": 0,
                        "total_tokens": 0,
                        "traces_count": 1,
                        "first_message": "",
                        "last_message": "",
                    }
                ]
            )
        raise AssertionError(f"unexpected ClickHouse query: {query}")

    analytics.execute_ch_query.side_effect = _execute
    view._fetch_session_names = mock.MagicMock(return_value={})
    view._fetch_end_user_info = mock.MagicMock(return_value={})
    hydrate = mock.MagicMock()

    with (
        mock.patch(
            "tracer.views.trace_session.SessionListQueryBuilderV2",
            _builder_class_mock(return_value=builder),
        ),
        mock.patch(
            "tracer.views.trace_session.AnnotationsLabels.objects.filter",
            return_value=[],
        ),
        mock.patch(
            "tracer.services.clickhouse.v2.query_builders.session_list."
            "hydrate_session_page_rows",
            hydrate,
        ),
    ):
        status, payload = TraceSessionView._list_sessions_clickhouse(
            view,
            request,
            project_id=str(uuid.uuid4()),
            project=None,
            analytics=analytics,
            validated_data={
                "filters": [],
                "sort_params": [],
                "page_number": 0,
                "page_size": 25,
            },
        )
    assert status == "ok"
    assert payload["table"][0]["session_id"] == session_id
    return hydrate


def test_session_list_selection_and_hydration_share_a_not_ready_state(monkeypatch):
    """NOT_READY during selection, READY a moment later (the first items
    landed): the page hydration SQL is built under the NOT_READY the page
    was selected under, and no content refs are hydrated. Before, the
    hydration build re-read READY over a page whose source was chosen under
    NOT_READY."""
    calls = _flip(monkeypatch, NOT_READY, READY)
    seen: list[tuple[str, TrajectoryReadState]] = []
    hydrate = _run_session_list(monkeypatch, seen)

    assert seen == [("selection", NOT_READY), ("hydration_sql", NOT_READY)]
    assert len(calls) == 1, "one read state for the whole page"
    hydrate.assert_not_called()


def test_session_list_selection_and_hydration_share_a_ready_state(monkeypatch):
    """READY during selection, NOT_READY afterwards: the SQL is built and
    its rows are hydrated under READY, never left with unresolved refs."""
    calls = _flip(monkeypatch, READY, NOT_READY)
    seen: list[tuple[str, TrajectoryReadState]] = []
    hydrate = _run_session_list(monkeypatch, seen)

    assert seen == [("selection", READY), ("hydration_sql", READY)]
    assert len(calls) == 1
    hydrate.assert_called_once()
    assert hydrate.call_args.kwargs["state"] is READY
    assert hydrate.call_args.kwargs["surface"] == "session_list"


def test_session_list_reads_no_state_for_a_page_that_needs_none(monkeypatch):
    """A selection that reads no state and returns no page probes nothing."""
    from tracer.tests.test_session_list_bounded_view import (
        _builder_class_mock,
        _view_and_request,
    )
    from tracer.views.trace_session import TraceSessionView

    calls = _flip(monkeypatch, READY)
    view, request = _view_and_request()
    builder = mock.MagicMock()
    builder.supports_candidate_first_page.return_value = True
    builder.build_candidate_page_query.return_value = ("candidate page", {})
    builder.build_candidate_count_query.return_value = ("candidate count", {})
    analytics = mock.MagicMock()

    def _execute(query, _params, **_kwargs):
        if query == "candidate page":
            return SimpleNamespace(data=[])
        if query == "candidate count":
            return SimpleNamespace(data=[{"total": 0}])
        raise AssertionError(f"unexpected ClickHouse query: {query}")

    analytics.execute_ch_query.side_effect = _execute
    with (
        mock.patch(
            "tracer.views.trace_session.SessionListQueryBuilderV2",
            _builder_class_mock(return_value=builder),
        ),
        mock.patch(
            "tracer.views.trace_session.AnnotationsLabels.objects.filter",
            return_value=[],
        ),
    ):
        status, payload = TraceSessionView._list_sessions_clickhouse(
            view,
            request,
            project_id=str(uuid.uuid4()),
            project=None,
            analytics=analytics,
            validated_data={
                "filters": [],
                "sort_params": [],
                "page_number": 4,
                "page_size": 30,
            },
        )
    assert status == "ok"
    assert payload["metadata"] == {"total_rows": 0}
    builder.build_candidate_count_query.assert_called_once_with()
    builder.build_page_hydration_query.assert_not_called()
    assert calls == []
