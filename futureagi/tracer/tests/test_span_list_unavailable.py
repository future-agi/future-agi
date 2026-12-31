"""Terminal diagnostics at the decorated span-list HTTP boundary."""

import csv
import io
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from django.db import DatabaseError
from structlog.contextvars import bound_contextvars, get_contextvars, merge_contextvars
from structlog.testing import capture_logs

from simulate.utils import recording_visibility
from tracer.selectors import trace_filter_reads
from tracer.selectors.trace_filter_reads import BoundedFilterPage, FilterReadAttempt
from tracer.services.read_deadlines import list_request_deadline
from tracer.services.read_deadlines.read_deadline import ReadDeadlineExceeded
from tracer.services.simulation_recordings import (
    RecordingLookupUnavailable,
    TraceEvidenceUnavailable,
)
from tracer.services.trajectdb.errors import TrajectDbError
from tracer.services.trajectdb.skill_replay_errors import (
    SKILL_LIST_TOO_LARGE_MESSAGE,
    SKILL_REPLAY_OVERFLOW_MESSAGE,
    SkillReplayBudgetExceeded,
)

try:
    from tracer.tests.test_bounded_trace_filter_reads import (
        _FakeBuilder,
        _FakeExecutor,
        _time_filter,
    )
except ModuleNotFoundError:
    class _FakeBuilder:
        def __init__(self, rows):
            self.rows = rows

    class _FakeExecutor:
        def __init__(self, _builder, fail=None):
            self.fail = fail

        def execute(self, *_args, **_kwargs):
            if self.fail:
                raise self.fail
            return SimpleNamespace(data=[])

    def _time_filter():
        return {"column_id": "created_at", "filter_config": {"filter_op": "between"}}
from tracer.views import observation_span as spans

pytestmark = pytest.mark.unit

ServerException = TrajectDbError
ConnectDatabaseError = TrajectDbError

PROJECT = "11111111-1111-4111-8111-111111111111"
VERSION = "22222222-2222-4222-8222-222222222222"
PRIVATE = "SELECT private_payload"
UNAVAILABLE = "Span data is temporarily unavailable. Please retry."
FILTERED = "Filtered span data is temporarily unavailable. Please retry."
START = datetime(2025, 1, 1, tzinfo=UTC)
# ``page_read`` replaces the selector the views call. Keep the real one for
# building a page from a statement that actually failed.
REAL_READ_BOUNDED_FILTER_PAGE = trace_filter_reads.read_bounded_filter_page


def list_request(route, *, strict=False):
    query = (
        {"project_id": PROJECT}
        if route == "observe"
        else {"project_version_id": VERSION}
    )
    if strict:
        query["allow_sampled"] = "false"
    return SimpleNamespace(
        method="GET",
        data={},
        query_params=query,
        organization=SimpleNamespace(pk="private-org"),
        user=SimpleNamespace(pk="private-user"),
    )


@pytest.fixture
def page_read(monkeypatch):
    page = BoundedFilterPage(
        rows=[],
        complete=True,
        has_more=False,
        status="complete",
        error_code=None,
        total_rows_lower_bound=0,
        elapsed_ms=1.0,
        query_count=1,
        rows_returned=0,
        result_payload_bytes=0,
        attempts=(),
    )
    read = MagicMock(return_value=page)
    monkeypatch.setattr(trace_filter_reads, "read_bounded_filter_page", read)
    monkeypatch.setattr(spans, "read_bounded_filter_page", read)
    return read


@pytest.fixture
def analytics(monkeypatch):
    service = MagicMock()
    service.execute_ch_query.return_value = SimpleNamespace(data=[])
    monkeypatch.setattr(spans, "TraceViewQueryService", lambda: service)
    return service


@pytest.fixture
def request_list(monkeypatch, page_read, analytics):
    monkeypatch.setattr(
        list_request_deadline, "bounded_list_postgres_reads", nullcontext
    )
    monkeypatch.setattr(spans.Project.objects, "get", MagicMock())
    monkeypatch.setattr(
        spans.ProjectVersion.objects,
        "get",
        MagicMock(return_value=SimpleNamespace(project_id=PROJECT)),
    )
    monkeypatch.setattr(spans.CustomEvalConfig, "objects", MagicMock())
    monkeypatch.setattr(spans, "get_annotation_labels_for_project", lambda _: [])
    monkeypatch.setattr(
        spans.SpanViewListBuilder, "supports_bounded_filter_scan", lambda _: True
    )
    # The Observe recording gate asks Postgres whether the organization has
    # any call before a page with traces is enriched; these unit tests read as
    # an organization with none.
    monkeypatch.setattr(
        recording_visibility, "organization_has_calls", lambda *_args, **_kw: False
    )

    def call(route, *, strict=False, deadline=None):
        request = list_request(route, strict=strict)
        view = spans.ObservationSpanView()
        view.request = request
        action = view.list_spans_observe if route == "observe" else view.list_spans
        with capture_logs(processors=[merge_contextvars]) as logs:
            response = action(request, read_deadline=deadline)
        return response, logs

    return call


def assert_unavailable(
    outcome,
    route,
    reason,
    phase,
    exc_class=None,
    store_code=None,
    message=UNAVAILABLE,
    code="service_unavailable",
):
    response, logs = outcome
    assert response.status_code == 503
    assert response.data["code"] == code
    assert response.data["result"] == message
    assert [e for e in logs if e["event"] == "span_list_unavailable"] == [
        {
            "event": "span_list_unavailable",
            "log_level": "warning",
            "route": route,
            "reason": reason,
            "phase": phase,
            "store_code": store_code,
            "exc_class": exc_class,
        }
    ]
    for private in (PROJECT, VERSION, "private-", PRIVATE):
        assert private not in repr(logs)
        assert private not in repr(response.data)


@pytest.mark.parametrize("route", ["observe", "prototype"])
def test_expiry_before_page(request_list, page_read, route):
    deadline = MagicMock()
    deadline.remaining_ms.side_effect = ReadDeadlineExceeded(PRIVATE)
    outcome = request_list(route, deadline=deadline)
    assert_unavailable(
        outcome, route, "deadline_before_page", "page", "ReadDeadlineExceeded"
    )
    page_read.assert_not_called()


def test_expiry_entering_scope(monkeypatch, request_list, page_read):
    @contextmanager
    def admission(deadline):
        deadline.remaining_ms(floor_ms=1)
        yield

    monkeypatch.setattr(list_request_deadline, "bounded_list_postgres_reads", admission)
    deadline = MagicMock()
    deadline.remaining_ms.side_effect = ReadDeadlineExceeded(PRIVATE)
    outcome = request_list("observe", deadline=deadline)
    assert_unavailable(
        outcome, "observe", "deadline_before_page", "scope", "ReadDeadlineExceeded"
    )
    page_read.assert_not_called()


@pytest.mark.parametrize("phase", ["enrichment", "response"])
def test_expiry_after_page(monkeypatch, request_list, page_read, phase):
    deadline = MagicMock()
    deadline.remaining_ms.return_value = 5_000

    def expire_then(value):
        def result(*_args, **_kwargs):
            deadline.remaining_ms.side_effect = ReadDeadlineExceeded(PRIVATE)
            return value

        return result

    if phase == "enrichment":
        page_read.side_effect = expire_then(page_read.return_value)
    else:
        monkeypatch.setattr(
            spans, "update_span_column_config_based_on_annotations", expire_then([])
        )
    outcome = request_list("observe", deadline=deadline)
    assert_unavailable(
        outcome, "observe", f"{phase}_deadline", phase, "ReadDeadlineExceeded"
    )


@pytest.mark.parametrize("route", ["observe", "prototype"])
def test_strict_total(request_list, route):
    with bound_contextvars(workspace_id="ambient-workspace", request_id="ambient-id"):
        outcome = request_list(route, strict=True)
        assert get_contextvars()["workspace_id"] == "ambient-workspace"
    if route == "observe":
        assert_unavailable(
            outcome,
            route,
            "strict_total_refused",
            "response",
            message=spans.EXACT_TOTAL_UNAVAILABLE_MESSAGE,
            code=spans.EXACT_TOTAL_UNAVAILABLE_CODE,
        )
    else:
        assert_unavailable(
            outcome,
            route,
            "strict_total_refused",
            "response",
            message=spans.EXACT_TOTAL_REFUSED_NO_CURSOR_MESSAGE,
        )
    # A retry cannot change the outcome, so the answer must not ask for one.
    assert "retry" not in outcome[0].data["result"].lower()
    response, logs = request_list(route)
    assert response.status_code == 200
    assert not any(e["event"] == "span_list_unavailable" for e in logs)


@pytest.mark.parametrize(
    ("route", "error", "reason", "code"),
    [
        ("observe", ServerException(PRIVATE, code=241), "clickhouse_unavailable", 241),
        (
            "prototype",
            ConnectDatabaseError(f"Code: 241. {PRIVATE}"),
            "clickhouse_unavailable",
            241,
        ),
        ("observe", EOFError(PRIVATE), "clickhouse_unavailable", None),
        ("observe", ServerException(PRIVATE, code=386), "clickhouse_shape", 386),
    ],
)
def test_query_failure(request_list, page_read, route, error, reason, code):
    page_read.side_effect = error
    assert_unavailable(
        request_list(route), route, reason, "page", type(error).__name__, code
    )


@pytest.mark.parametrize(
    "error", [RecordingLookupUnavailable, TraceEvidenceUnavailable]
)
def test_observe_recording_verdict_not_reached(request_list, page_read, error):
    # The Observe page is unavailable, as for a read that did not finish, and
    # the log names the recording verdict rather than a ClickHouse outcome.
    page_read.side_effect = error(PRIVATE)
    assert_unavailable(
        request_list("observe"),
        "observe",
        "recording_verdict_unavailable",
        "page",
        error.__name__,
    )


def test_prototype_shape_error_keeps_existing_status(request_list, page_read):
    page_read.side_effect = ServerException(PRIVATE, code=386)
    response, logs = request_list("prototype")
    assert response.status_code == 400
    assert not any(e["event"] == "span_list_unavailable" for e in logs)
    assert PRIVATE not in repr(response.data)


@pytest.mark.parametrize("route", ["observe", "prototype"])
@pytest.mark.parametrize(
    ("error", "store_code"),
    [
        (ServerException(SKILL_REPLAY_OVERFLOW_MESSAGE, code=395), 395),
        (SkillReplayBudgetExceeded(SKILL_REPLAY_OVERFLOW_MESSAGE), None),
    ],
    ids=["throw-if", "paged"],
)
def test_skill_replay_overflow_asks_to_narrow(
    request_list, page_read, route, error, store_code
):
    # A fixed size refusal: the answer names the way out, not a retry.
    page_read.side_effect = error
    assert_unavailable(
        request_list(route),
        route,
        "skill_replay_too_large",
        "page",
        type(error).__name__,
        store_code,
        message=SKILL_LIST_TOO_LARGE_MESSAGE,
        code="runtime_read_too_large",
    )


@pytest.mark.parametrize(("route", "expected"), [("observe", 500), ("prototype", 400)])
def test_unrelated_throw_if_keeps_existing_status(
    request_list, page_read, route, expected
):
    page_read.side_effect = ServerException(PRIVATE, code=395)
    response, logs = request_list(route)
    assert response.status_code == expected
    assert not any(e["event"] == "span_list_unavailable" for e in logs)
    assert PRIVATE not in repr(response.data)


def test_wrapped_server_deadline_keeps_code(request_list, page_read):
    def capped_read(**_kwargs):
        raise ReadDeadlineExceeded(PRIVATE) from ServerException(PRIVATE, code=159)

    page_read.side_effect = capped_read
    outcome = request_list("observe")
    assert_unavailable(
        outcome, "observe", "clickhouse_unavailable", "page", "ServerException", 159
    )


@pytest.mark.parametrize("route", ["observe", "prototype"])
@pytest.mark.parametrize(
    ("attempt_code", "reason"),
    [(241, "clickhouse_unavailable"), (None, "bounded_statement_failed")],
)
def test_failed_filtered_statement(
    request_list, page_read, route, attempt_code, reason
):
    exc_class = "ServerException" if attempt_code else "TimeoutError"
    attempt = FilterReadAttempt(
        kind="classify",
        slice_start=START,
        slice_end=START,
        elapsed_ms=1.0,
        rows_returned=0,
        result_payload_bytes=0,
        error_code="read_budget_exceeded",
        store_code=attempt_code,
        exc_class=exc_class,
    )
    page_read.return_value = replace(
        page_read.return_value,
        complete=False,
        error_code=attempt.error_code,
        attempts=(attempt,),
        terminal_failure=attempt,
    )
    assert_unavailable(
        request_list(route), route, reason, "page", exc_class, attempt_code, FILTERED
    )


def budget_failure(kind, code):
    return FilterReadAttempt(
        kind=kind,
        slice_start=START,
        slice_end=START,
        elapsed_ms=1.0,
        rows_returned=0,
        result_payload_bytes=0,
        error_code="read_budget_exceeded",
        store_code=code,
        exc_class="ServerException",
        failure_reason="clickhouse_unavailable",
    )


@pytest.mark.parametrize("route", ["observe", "prototype"])
def test_reports_the_statement_that_ended_the_page(request_list, page_read, route):
    # An optional probe that hit its memory cap was recovered from; the
    # required seed after it timed out and ended the page. Both failures carry
    # the same error code, and the probe comes first in the history.
    probe = budget_failure("seed_density_probe", 241)
    required = budget_failure("seed", 159)
    page_read.return_value = replace(
        page_read.return_value,
        complete=False,
        error_code="read_budget_exceeded",
        attempts=(probe, required),
        terminal_failure=required,
    )
    assert_unavailable(
        request_list(route),
        route,
        "clickhouse_unavailable",
        "page",
        "ServerException",
        159,
        FILTERED,
    )


def admission_timeout():
    # How the query service reports a read that failed admission: a code-less
    # built-in timeout, wrapped with its cause.
    error = ReadDeadlineExceeded(PRIVATE)
    error.__cause__ = TimeoutError(PRIVATE)
    return error


@pytest.mark.parametrize("route", ["observe", "prototype"])
@pytest.mark.parametrize(
    ("error", "reason", "exc_class"),
    [
        (admission_timeout, "clickhouse_unavailable", "TimeoutError"),
        (
            lambda: ReadDeadlineExceeded(PRIVATE),
            "deadline_before_page",
            "ReadDeadlineExceeded",
        ),
    ],
    ids=["wrapped-admission-timeout", "local-deadline"],
)
def test_a_timeout_has_one_reason_on_both_query_paths(
    request_list, page_read, route, error, reason, exc_class
):
    # Direct read: the exception reaches the view.
    page_read.side_effect = error()
    assert_unavailable(request_list(route), route, reason, "page", exc_class)

    # Bounded read: the selector records the same failure on an attempt.
    builder = _FakeBuilder([])
    bounded = REAL_READ_BOUNDED_FILTER_PAGE(
        builder=builder,
        analytics=_FakeExecutor(builder, fail=error()),
        filters=[_time_filter()],
        key_field="id",
        page_number=0,
        page_size=25,
        deadline_ms=5_000,
    )
    assert bounded.complete is False
    assert bounded.terminal_failure is bounded.attempts[0]
    assert bounded.terminal_failure.store_code is None
    assert PRIVATE not in repr(bounded)
    page_read.side_effect = None
    page_read.return_value = bounded
    assert_unavailable(
        request_list(route), route, reason, "page", exc_class, message=FILTERED
    )


@pytest.mark.parametrize("route", ["observe", "prototype"])
@pytest.mark.parametrize("error_code", ["scan_budget_exceeded", "deadline_exceeded"])
def test_incomplete_filtered_page(request_list, page_read, route, error_code):
    page_read.return_value = replace(
        page_read.return_value, complete=False, error_code=error_code
    )
    # Only the Observe numbered page names the deterministic scan limit; a
    # deadline may clear on retry, and the prototype list is unchanged.
    message = (
        spans.SCAN_BUDGET_EXCEEDED_MESSAGE
        if route == "observe" and error_code == "scan_budget_exceeded"
        else FILTERED
    )
    assert_unavailable(
        request_list(route), route, "bounded_read_incomplete", "page", message=message
    )


@pytest.mark.parametrize("route", ["observe", "prototype"])
def test_filter_unsupported(monkeypatch, request_list, route):
    builder = spans.SpanViewListBuilder
    monkeypatch.setattr(builder, "supports_bounded_filter_scan", lambda _: False)
    monkeypatch.setattr(
        builder,
        "bounded_filter_degraded_error_code",
        lambda _: "unsupported_filter_modifiers",
    )
    assert_unavailable(
        request_list(route), route, "filter_unsupported", "page", message=FILTERED
    )


@pytest.mark.parametrize("route", ["observe", "prototype"])
def test_content_replay_and_enrichment_error(request_list, page_read, analytics, route):
    page_read.return_value = replace(
        page_read.return_value,
        rows=[
            {
                "project_id": PROJECT,
                "trace_id": "private-trace",
                "id": "private-span",
                "start_time": START,
                "observation_type": "llm",
                "service_name": "private-service",
            }
        ],
    )
    message = (
        UNAVAILABLE
        if route == "observe"
        else "Span data changed during hydration. Please retry."
    )
    outcome = request_list(route)
    assert_unavailable(
        outcome, route, "content_replay_incomplete", "enrichment", message=message
    )
    analytics.execute_ch_query.side_effect = ServerException(PRIVATE, code=241)
    outcome = request_list(route)
    assert_unavailable(
        outcome, route, "clickhouse_unavailable", "enrichment", "ServerException", 241
    )


@pytest.mark.parametrize("route", ["observe", "prototype"])
def test_scope_cleanup_replaces_pending_failure(
    monkeypatch, request_list, page_read, route
):
    @contextmanager
    def failed_cleanup(_deadline):
        yield
        raise DatabaseError(PRIVATE)

    monkeypatch.setattr(
        list_request_deadline, "bounded_list_postgres_reads", failed_cleanup
    )
    page_read.side_effect = ServerException(PRIVATE, code=241)
    outcome = request_list(route)
    assert_unavailable(
        outcome, route, "postgres_read_unavailable", "scope", "DatabaseError"
    )
    page_read.assert_called_once()


@pytest.mark.usefixtures("request_list")
def test_truncated_export_reports_no_list_failure(monkeypatch):
    # The export reads the decorated Observe list action page by page. A later
    # page's 503 ends the CSV early; the caller still receives HTTP 200.
    pages = iter(
        [
            lambda view: view._gm.success_response(
                {
                    "table": [{"span_id": "span-1"}],
                    "metadata": {
                        "has_more": True,
                        "next_cursor": "next-page",
                        "query_complete": True,
                    },
                }
            ),
            lambda view: view._span_list_503(
                spans._SpanListFailure("bounded_read_incomplete"), FILTERED
            ),
        ]
    )
    monkeypatch.setattr(
        spans.ObservationSpanView,
        "list_spans_observe",
        lambda view, *_args, **_kwargs: next(pages)(view),
    )
    projects = MagicMock()
    projects.return_value.first.return_value = SimpleNamespace(name="Observe")
    monkeypatch.setattr(spans.Project.objects, "filter", projects)
    request = list_request("observe")
    view = spans.ObservationSpanView()
    view.request = request

    with capture_logs(processors=[merge_contextvars]) as logs:
        response = view.get_spans_export_data(request)

    assert response.status_code == 200
    body = (
        b"".join(response.streaming_content)
        if getattr(response, "streaming", False)
        else response.content
    )
    assert list(csv.reader(io.StringIO(body.decode()))) == [
        ["span_id"],
        ["span-1"],
        [
            "# export truncated after 1 rows; refine filters to export a complete bounded page"
        ],
    ]
    events = [entry["event"] for entry in logs]
    assert "observation_span_export_page_failed" in events
    assert "span_list_unavailable" not in events
