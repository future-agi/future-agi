"""Request-owned wall coverage for trace/span list actions."""

from __future__ import annotations

import time
from contextlib import contextmanager
from types import SimpleNamespace
from unittest import mock

import pytest
from django.conf import settings

from tfc.tests.lagging_replica import lagging_replica  # noqa: F401  (fixture)
from tracer.services.clickhouse import list_request_deadline as list_deadline
from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded


@pytest.mark.unit
def test_list_postgres_statements_are_uncapped_with_scoped_restoration(monkeypatch):
    from tracer.tests.test_postgres_application_read_policy import FakePostgres

    pg = FakePostgres(outer=True)
    monkeypatch.setattr(list_deadline, "connection", pg)
    monkeypatch.setattr(list_deadline.transaction, "atomic", pg.atomic)
    deadline = mock.MagicMock()
    deadline.remaining_ms.return_value = 8_000
    with list_deadline.bounded_list_postgres_reads(deadline):
        assert pg.events == []
        assert pg.execute("SELECT first") == "SELECT first"
        assert pg.execute("SELECT second") == "SELECT second"
    assert pg.query_timeouts == ["0", "0"]
    assert pg.timeout == "750ms" and pg.in_atomic_block and not pg.wrappers


@pytest.mark.unit
def test_list_postgres_driver_failure_is_not_misclassified_as_timeout(monkeypatch):
    from tracer.services.postgres_read_policy import ApplicationPostgresReadError
    from tracer.tests.test_postgres_application_read_policy import FakePostgres

    pg = FakePostgres(outer=True, failure="statement")
    monkeypatch.setattr(list_deadline, "connection", pg)
    monkeypatch.setattr(list_deadline.transaction, "atomic", pg.atomic)
    deadline = mock.MagicMock()
    deadline.remaining_ms.return_value = 8_000
    with pytest.raises(ApplicationPostgresReadError) as caught:
        with list_deadline.bounded_list_postgres_reads(deadline):
            pg.execute("SELECT private")
    assert not isinstance(caught.value, ReadDeadlineExceeded)
    assert "private" not in str(caught.value)
    assert pg.in_atomic_block and pg.timeout == "750ms"


def _request():
    organization = SimpleNamespace(id="22222222-2222-4222-8222-222222222222")
    return SimpleNamespace(
        method="GET",
        data={},
        query_params={},
        validated_query_data={},
        organization=organization,
        workspace=SimpleNamespace(
            id="33333333-3333-4333-8333-333333333333", is_default=False
        ),
        user=SimpleNamespace(id="user-1", organization=organization),
    )


def _call_prototype_traces(monkeypatch, events, deadline):
    from tracer.views import trace as trace_view

    request = _request()
    request.validated_query_data = {
        "project_version_id": "project-version-1",
        "filters": [],
    }
    request.query_params = dict(request.validated_query_data)
    project_scope = mock.MagicMock()
    project_scope.filter.return_value.first.side_effect = lambda: (
        events.append("postgres_scope") or object()
    )
    monkeypatch.setattr(
        trace_view,
        "_project_version_queryset_for_request",
        lambda _request: project_scope,
    )
    monkeypatch.setattr(trace_view, "V2AnalyticsQueryService", mock.MagicMock)

    def dispatch(*_args, **kwargs):
        events.append("clickhouse_dispatch")
        assert kwargs["read_deadline"] is deadline
        return "prototype-traces"

    monkeypatch.setattr(trace_view.TraceView, "_list_traces_clickhouse", dispatch)
    view = trace_view.TraceView()
    view.request = request
    return trace_view.TraceView.list_traces(view, request)


def _call_observe_traces(monkeypatch, events, deadline):
    from tracer.views import trace as trace_view

    request = _request()
    request.validated_query_data = {
        "project_id": "project-1",
        "filters": [],
    }
    request.query_params = dict(request.validated_query_data)
    project_scope = mock.MagicMock()
    project_scope.filter.return_value.first.side_effect = lambda: (
        events.append("postgres_scope") or SimpleNamespace(trace_type="observe")
    )
    monkeypatch.setattr(
        trace_view, "_project_queryset_for_request", lambda _request: project_scope
    )
    monkeypatch.setattr(
        trace_view, "_get_request_organization", lambda _request: request.organization
    )
    monkeypatch.setattr(
        trace_view, "bind_request_my_annotations_principal", lambda _r, filters: filters
    )
    monkeypatch.setattr(trace_view, "V2AnalyticsQueryService", mock.MagicMock)

    def dispatch(*_args, **kwargs):
        events.append("clickhouse_dispatch")
        assert kwargs["read_deadline"] is deadline
        return "observe-traces"

    monkeypatch.setattr(
        trace_view.TraceView, "_list_traces_of_session_clickhouse", dispatch
    )
    view = trace_view.TraceView()
    view.request = request
    return trace_view.TraceView.list_traces_of_session(view, request)


def _call_voice_calls(monkeypatch, events, deadline):
    from tracer.views import trace as trace_view

    request = _request()
    request.validated_query_data = {
        "project_id": "project-1",
        "filters": [],
        "page": 1,
        "page_size": 30,
    }
    request.query_params = dict(request.validated_query_data)
    project_scope = mock.MagicMock()
    project_scope.filter.return_value.first.side_effect = lambda: (
        events.append("postgres_scope") or object()
    )
    monkeypatch.setattr(
        trace_view,
        "request_project_queryset",
        lambda _request, **_kwargs: project_scope,
    )
    monkeypatch.setattr(
        trace_view, "bind_request_my_annotations_principal", lambda _r, filters: filters
    )
    monkeypatch.setattr(trace_view, "V2AnalyticsQueryService", mock.MagicMock)

    def dispatch(*_args, **kwargs):
        events.append("clickhouse_dispatch")
        assert kwargs["read_deadline"] is deadline
        return "voice-calls"

    monkeypatch.setattr(trace_view.TraceView, "_list_voice_calls_clickhouse", dispatch)
    view = trace_view.TraceView()
    view.request = request
    return trace_view.TraceView.list_voice_calls(view, request)


def _call_prototype_spans(monkeypatch, events, deadline):
    from tracer.views import observation_span as span_view

    request = _request()
    serializer = mock.MagicMock()
    serializer.is_valid.return_value = True
    serializer.validated_data = {
        "project_version_id": "project-version-1",
        "filters": [],
    }
    request.query_params = dict(serializer.validated_data)
    monkeypatch.setattr(
        span_view, "SpanListQuerySerializer", lambda **_kwargs: serializer
    )
    monkeypatch.setattr(
        span_view.ProjectVersion.objects,
        "get",
        lambda *_args, **_kwargs: (
            events.append("postgres_scope") or SimpleNamespace(project_id="project-1")
        ),
    )
    monkeypatch.setattr(
        span_view, "_project_workspace_scope_q", lambda *_args, **_kwargs: object()
    )
    monkeypatch.setattr(
        span_view, "_get_request_organization", lambda _request: request.organization
    )
    monkeypatch.setattr(
        span_view, "bind_request_my_annotations_principal", lambda _r, filters: filters
    )
    monkeypatch.setattr(span_view, "V2AnalyticsQueryService", mock.MagicMock)

    def dispatch(*_args, **kwargs):
        events.append("clickhouse_dispatch")
        assert kwargs["read_deadline"] is deadline
        return "prototype-spans"

    monkeypatch.setattr(
        span_view.ObservationSpanView,
        "_list_spans_non_observe_clickhouse",
        dispatch,
    )
    view = span_view.ObservationSpanView()
    view.request = request
    return span_view.ObservationSpanView.list_spans(view, request)


def _call_observe_spans(monkeypatch, events, deadline):
    from tracer.views import observation_span as span_view

    request = _request()
    request.validated_query_data = {
        "project_id": "project-1",
        "filters": [],
        "page_number": 0,
        "page_size": 30,
    }
    request.query_params = dict(request.validated_query_data)
    monkeypatch.setattr(
        span_view.Project.objects,
        "get",
        lambda *_args, **_kwargs: events.append("postgres_scope") or object(),
    )
    monkeypatch.setattr(
        span_view, "_project_workspace_scope_q", lambda *_args, **_kwargs: object()
    )
    monkeypatch.setattr(
        span_view, "_get_request_organization", lambda _request: request.organization
    )
    monkeypatch.setattr(
        span_view, "bind_request_my_annotations_principal", lambda _r, filters: filters
    )
    monkeypatch.setattr(span_view, "V2AnalyticsQueryService", mock.MagicMock)

    def dispatch(*_args, **kwargs):
        events.append("clickhouse_dispatch")
        assert kwargs["read_deadline"] is deadline
        return "observe-spans"

    monkeypatch.setattr(
        span_view.ObservationSpanView, "_list_spans_clickhouse", dispatch
    )
    view = span_view.ObservationSpanView()
    view.request = request
    return span_view.ObservationSpanView.list_spans_observe(view, request)


@pytest.mark.unit
@pytest.mark.parametrize(
    "call_boundary",
    [
        _call_prototype_traces,
        _call_observe_traces,
        _call_voice_calls,
        _call_prototype_spans,
        _call_observe_spans,
    ],
    ids=[
        "prototype-traces",
        "observe-traces",
        "voice-calls",
        "prototype-spans",
        "observe-spans",
    ],
)
def test_list_deadline_precedes_tenant_scope_and_reaches_clickhouse(
    monkeypatch, call_boundary
):
    from tfc.utils import api_contracts

    events = []
    deadline = mock.MagicMock()
    deadline.remaining_ms.return_value = 8_000

    def start(wall_ms):
        assert wall_ms == settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS
        events.append("deadline_started")
        return deadline

    @contextmanager
    def postgres_scope(received_deadline):
        assert received_deadline is deadline
        events.append("postgres_budget_entered")
        try:
            yield
        finally:
            events.append("postgres_budget_exited")

    monkeypatch.setattr(list_deadline.ReadDeadline, "start", start)
    monkeypatch.setattr(list_deadline, "bounded_list_postgres_reads", postgres_scope)

    def validate(_serializer_class, data, **_kwargs):
        events.append("request_validation")
        return SimpleNamespace(validated_data=dict(data)), {}, True

    monkeypatch.setattr(api_contracts, "_validate_serializer", validate)

    response = call_boundary(monkeypatch, events, deadline)

    assert response in {
        "prototype-traces",
        "observe-traces",
        "voice-calls",
        "prototype-spans",
        "observe-spans",
    }
    assert events == [
        "deadline_started",
        "postgres_budget_entered",
        "request_validation",
        "postgres_scope",
        "clickhouse_dispatch",
        "postgres_budget_exited",
    ]
    deadline.remaining_ms.assert_not_called()  # Scope/reader admission is mocked.


@pytest.mark.unit
def test_expired_scope_blocks_list_dispatch_and_returns_sanitized_503(monkeypatch):
    from tracer.views import trace as trace_view

    deadline = mock.MagicMock()
    monkeypatch.setattr(list_deadline.ReadDeadline, "start", lambda _wall: deadline)

    @contextmanager
    def expired_scope(_deadline):
        raise ReadDeadlineExceeded("private PostgreSQL scope details")
        yield

    monkeypatch.setattr(list_deadline, "bounded_list_postgres_reads", expired_scope)
    dispatch = mock.MagicMock()
    monkeypatch.setattr(trace_view.TraceView, "_list_traces_clickhouse", dispatch)
    request = _request()
    view = trace_view.TraceView()
    view.request = request
    view._gm = SimpleNamespace(
        custom_error_response=lambda response_status, message, code: SimpleNamespace(
            status_code=response_status,
            data={"message": message, "code": code},
        )
    )

    response = trace_view.TraceView.list_traces(view, request)

    assert response.status_code == 503
    assert response.data["code"] == "service_unavailable"
    assert "temporarily unavailable" in response.data["message"]
    assert "private" not in str(response.data)
    dispatch.assert_not_called()


@pytest.mark.unit
def test_late_list_result_remains_usable(monkeypatch):
    deadline = mock.MagicMock()
    deadline.remaining_ms.side_effect = ReadDeadlineExceeded("private formatter timing")
    monkeypatch.setattr(list_deadline.ReadDeadline, "start", lambda _wall: deadline)

    @contextmanager
    def open_scope(_deadline):
        yield

    monkeypatch.setattr(
        list_deadline,
        "bounded_list_postgres_reads",
        open_scope,
    )

    class GeneralMethods:
        @staticmethod
        def custom_error_response(response_status, message, code):
            return SimpleNamespace(
                status_code=response_status,
                data={"message": message, "code": code},
            )

    @list_deadline.bounded_list_request(
        wall_ms=9_500,
        resource="test",
        unavailable_message="Rows are temporarily unavailable. Please retry.",
    )
    def late_success(_view, _request, **_kwargs):
        return SimpleNamespace(status_code=200, data={"private": "stale"})

    response = late_success(
        SimpleNamespace(_gm=GeneralMethods()),
        SimpleNamespace(),
    )

    assert response.status_code == 200
    assert response.data == {"private": "stale"}


# --- The page read capped at the wall (``page_read_alias``), on a real database ----


class _DecoratedView:
    _gm = SimpleNamespace(
        custom_error_response=lambda status_code, *_args, **_kwargs: SimpleNamespace(
            status_code=status_code
        )
    )


def _run_decorated(body, *, wall_ms=30_000, page_read_alias=None):
    """Run ``body`` as a list action under ``bounded_list_request``."""

    @list_deadline.bounded_list_request(
        wall_ms=wall_ms,
        resource="test_rows",
        unavailable_message="Unavailable.",
        page_read_alias=page_read_alias,
    )
    def action(view, request, *args, **kwargs):
        kwargs.pop("read_deadline")
        return body()

    return action(_DecoratedView(), SimpleNamespace())


def _statement_timeout_ms(db) -> int:
    from tracer.tests.test_recording_responses_tracer import _timeout_ms

    with db.cursor() as cursor:
        cursor.execute("SHOW statement_timeout")
        return _timeout_ms(cursor.fetchone()[0])


def _holds_no_transaction(db) -> bool:
    from psycopg.pq import TransactionStatus

    return (
        not db.in_atomic_block
        and db.get_autocommit()
        and db.connection.info.transaction_status == TransactionStatus.IDLE
    )


@pytest.mark.django_db(transaction=True)
def test_a_list_naming_default_caps_each_statement_and_holds_no_transaction():
    from django.db import connection

    seen = []

    def body():
        for _ in range(2):
            seen.append(_statement_timeout_ms(connection))
            assert _holds_no_transaction(connection)
        return SimpleNamespace(status_code=200)

    response = _run_decorated(body, page_read_alias=lambda view: "default")

    assert response.status_code == 200
    assert len(seen) == 2
    assert all(0 < timeout <= 30_000 for timeout in seen)
    assert seen[1] <= seen[0]
    assert _holds_no_transaction(connection)


@pytest.mark.django_db(transaction=True)
def test_a_list_naming_a_replica_caps_it_and_keeps_default_as_today(
    lagging_replica,  # noqa: F811
):
    from django.db import connection

    seen = {}

    def body():
        seen["replica"] = _statement_timeout_ms(lagging_replica.connection)
        seen["default"] = _statement_timeout_ms(connection)
        for db in (connection, lagging_replica.connection):
            assert _holds_no_transaction(db)
        return SimpleNamespace(status_code=200)

    response = _run_decorated(body, page_read_alias=lambda view: lagging_replica.alias)

    assert response.status_code == 200
    # Inside its own transaction on the replica, the read is capped.
    assert 0 < seen["replica"] <= 30_000
    # ``default`` (the recording lookups) is checked against the wall but
    # left uncapped, as today.
    assert seen["default"] == 0


@pytest.mark.django_db(transaction=True)
def test_a_list_without_the_option_leaves_its_statements_uncapped():
    from django.db import connection

    seen = []

    def body():
        seen.append(_statement_timeout_ms(connection))
        assert _holds_no_transaction(connection)
        return SimpleNamespace(status_code=200)

    response = _run_decorated(body)

    assert response.status_code == 200
    assert seen == [0]


@pytest.mark.django_db(transaction=True)
def test_a_slow_statement_on_default_is_stopped_at_the_wall():
    from django.db import OperationalError, connection

    stopped = []

    def body():
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_sleep(30)")
        except OperationalError as exc:
            stopped.append(exc)
            raise
        return SimpleNamespace(status_code=200)

    started = time.monotonic()
    response = _run_decorated(
        body, wall_ms=2_000, page_read_alias=lambda view: "default"
    )

    assert response.status_code == 503
    assert len(stopped) == 1
    assert "statement timeout" in str(stopped[0])
    assert time.monotonic() - started < 10
    assert _holds_no_transaction(connection)
