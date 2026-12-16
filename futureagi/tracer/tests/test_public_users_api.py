"""Endpoint tests for the public per-user analytics API.

``GET /tracer/public/v1/projects/<project_id>/users/`` lists the end users
active in one project over a required half-open ``[from, to)`` window, with
the aggregates the Observe Users view shows (traces, sessions, cost, tokens,
latency and the rest), newest activity first, with a signed cursor.

The rows come from ``UsersListManager``, the reader behind the Observe Users
view. These tests replace only its page read (``_read_cursor_page``) with an
in-memory one that honours what the manager was built with: the project
scope, the window in its filters and the cursor's checkpoint. So the scope,
the window and the paging the route hands the manager are what decide the
rows the tests see.
"""

import uuid
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.models import OrgApiKey
from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from tfc.constants.levels import Level
from tracer.services.clickhouse.query_builders.base import BaseQueryBuilder
from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded
from tracer.services.users_list_manager import (
    USER_LIST_CURSOR_ORDER,
    UserCursorRead,
    UsersListManager,
)
from tracer.tests.eval_task_factories import make_config, make_template
from tracer.tests.test_public_api_viewer_write import _mint, _person

# Fixtures and helpers shared with the rest of the public query API tests.
from tracer.tests.test_public_query_api import (  # noqa: F401
    _client_for,
    _new_key,
    _project,
    api_key,
    key_client,
)

BASE = "/tracer/public/v1/projects"
NOW = datetime.now(UTC).replace(microsecond=0)
FROM = NOW - timedelta(hours=3)
TO = NOW
INSIDE = NOW - timedelta(hours=2)

# The per-user metrics the Users view shows beside usage and cost; the route
# must ask the manager to hydrate every one of them.
UI_METRIC_COLUMNS = {
    "num_sessions",
    "avg_session_duration",
    "avg_trace_latency",
    "num_llm_calls",
    "num_guardrails_triggered",
    "num_active_days",
    "num_traces_with_errors",
    "bool_eval_pass_rate",
}


def _iso(value):
    return value.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _public_time(value):
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _naive(value):
    if value is None or value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


def _url(project):
    return f"{BASE}/{project.id}/users/"


def _window(**params):
    return {"from": _iso(FROM), "to": _iso(TO), **params}


def _get(client, project, **params):
    return client.get(_url(project), params)


def _ok(response):
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()


def _ids(body):
    return [row["id"] for row in body["data"]]


def _row(project, user_id, at, *, first_seen=None, **metrics):
    """One Users row in the shape ``UserListQueryBuilder.format_rows`` gives.

    ``_at`` is the user's last activity the in-memory reader orders and
    windows by (``None`` sorts last, as ``NULLS LAST`` does); it is never
    published. ``activated_at`` is the user's lifetime first sighting
    (``end_users.first_seen``), so it may be long before the window; by
    default it is a month before ``FROM``.
    """
    activity = _naive(at)
    stamp = activity.isoformat() if activity is not None else None
    first = _naive(first_seen or FROM - timedelta(days=30))
    row = {
        "_at": activity,
        "user_id": user_id,
        "user_id_type": "email",
        "user_id_hash": None,
        "end_user_id": str(uuid.uuid4()),
        "project_id": str(project.id),
        "activated_at": first.isoformat(),
        "last_active": stamp,
        "total_cost": 0.0,
        "total_tokens": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "num_traces": 1,
        "num_sessions": 0,
        "avg_session_duration": 0,
        "avg_trace_latency": 0,
        "num_llm_calls": 0,
        "num_guardrails_triggered": 0,
        "num_active_days": 1,
        "num_traces_with_errors": 0,
        "bool_eval_pass_rate": 0,
        "avg_output_float": 0,
        "cost_coverage": {
            "status": "complete",
            "known_subtotal": 0.0,
            "known_fact_count": 0,
            "unknown_fact_count": 0,
        },
    }
    row.update(metrics)
    return row


def _manager_order(rows):
    """``ORDER BY last_active DESC NULLS LAST, end_user_id DESC``."""
    ordered = sorted(rows, key=lambda row: row["end_user_id"], reverse=True)
    return sorted(
        ordered,
        key=lambda row: (
            row["_at"] is None,
            -row["_at"].timestamp() if row["_at"] is not None else 0,
        ),
    )


@contextmanager
def _users(*rows, degraded=False):
    """Serve ``rows`` through ``UsersListManager``'s page read.

    The fake reads only the projects the manager is scoped to, only inside
    the window its filters (or the cursor) carry, and resumes after the
    cursor's checkpoint. Each call is recorded for the tests to inspect.
    """
    calls = []

    def read(manager, *, page_size, cursor=None, page_wall=True):
        if cursor is None:
            start, end = BaseQueryBuilder.parse_time_range(manager.filters)
        else:
            start, end = cursor.window_start, cursor.window_end
        start, end = _naive(start), _naive(end)
        calls.append(
            SimpleNamespace(
                organization_id=manager.organization_id,
                scope=list(manager.scoped_project_ids),
                empty_scope=manager.empty_scope,
                window=(start, end),
                requested_columns=set(manager.requested_columns),
                page_size=page_size,
                cursor=cursor,
            )
        )
        scope = set(manager.scoped_project_ids)
        matching = _manager_order(
            [
                row
                for row in rows
                if row["project_id"] in scope
                and (row["_at"] is None or start <= row["_at"] < end)
            ]
        )
        seen_before = 0
        if cursor is not None:
            assert cursor.order[0] == USER_LIST_CURSOR_ORDER
            ids = [row["end_user_id"] for row in matching]
            matching = matching[ids.index(str(cursor.order[2])) + 1 :]
            seen_before = cursor.seen_rows
        page = matching[:page_size]
        has_more = len(matching) > page_size
        last = page[-1] if page else None
        return UserCursorRead(
            payload={
                "table": [
                    {key: value for key, value in row.items() if key != "_at"}
                    for row in page
                ],
                "has_more": has_more,
                "count_is_lower_bound": has_more,
                "query_complete": not degraded,
                "query_status": "degraded" if degraded else "complete",
                "query_exact": True,
                "query_provenance": "physical_latest_users",
                "ordering_exact": True,
                "approximate_fields": [],
            },
            window_start=start,
            window_end=end,
            checkpoint_order=(
                (USER_LIST_CURSOR_ORDER, last["_at"], last["end_user_id"])
                if last is not None
                else None
            ),
            seen_rows=seen_before + len(page),
            has_more=has_more,
            unseen_row_proven=has_more,
        )

    with patch.object(
        UsersListManager, "_read_cursor_page", autospec=True, side_effect=read
    ):
        yield calls


def _other_org_project(name):
    """A project in a second organization, with its own owner and workspace."""
    other_org = Organization.objects.create(name=f"{name} Org")
    other_user = User.objects.create_user(
        email=f"pu-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Other User",
        organization=other_org,
    )
    other_workspace = Workspace.no_workspace_objects.create(
        name=f"{name} Workspace",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=other_user,
    )
    return _project(other_org, other_workspace, name)


@pytest.fixture
def project(db, organization, workspace):
    return _project(organization, workspace, "Public Users")


# ---------------------------------------------------------------------------
# what is listed
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_lists_this_projects_users_with_their_aggregates(
    key_client,  # noqa: F811
    organization,
    workspace,
    project,
):
    # A lifetime first sighting long before the window, and a last activity
    # (the latest span end) just after ``to`` from a span that started inside
    # it: both come back as the manager read them, not clipped to the window.
    first_seen = FROM - timedelta(days=200)
    ended_after_to = TO + timedelta(seconds=2)
    alice = _row(
        project,
        "alice@example.com",
        INSIDE,
        first_seen=first_seen,
        last_active=_naive(ended_after_to).isoformat(),
        total_cost=0.0123,
        total_tokens=150,
        input_tokens=100,
        output_tokens=50,
        num_traces=4,
        num_sessions=2,
        avg_session_duration=30.25,
        avg_trace_latency=812.5,
        num_llm_calls=6,
        num_guardrails_triggered=1,
        num_active_days=1,
        num_traces_with_errors=1,
        bool_eval_pass_rate=75.0,
        cost_coverage={
            "status": "partial",
            "known_subtotal": 0.0123,
            "known_fact_count": 5,
            "unknown_fact_count": 1,
        },
    )
    sibling = _project(organization, workspace, "Public Users Sibling")
    elsewhere = _row(sibling, "bob@example.com", INSIDE)

    with _users(alice, elsewhere) as calls:
        body = _ok(_get(key_client, project, **_window()))

    assert body["data"] == [
        {
            "id": alice["end_user_id"],
            "user_id": "alice@example.com",
            "user_id_type": "email",
            "first_active": _public_time(first_seen),
            "last_active": _public_time(ended_after_to),
            "trace_count": 4,
            "session_count": 2,
            "error_trace_count": 1,
            "llm_call_count": 6,
            "guardrails_triggered": 1,
            "active_days": 1,
            "total_cost": 0.0123,
            "cost_coverage": {
                "status": "partial",
                "known_subtotal": 0.0123,
                "known_fact_count": 5,
                "unknown_fact_count": 1,
            },
            "input_tokens": 100,
            "output_tokens": 50,
            "total_tokens": 150,
            "avg_trace_latency_ms": 812.5,
            "avg_session_duration_s": 30.25,
            "eval_pass_rate": 75.0,
        }
    ]
    assert body["has_more"] is False
    assert body["next_cursor"] is None
    assert body["degraded"] is False
    # One read, scoped to this project of the key's organization, with the
    # Users view's metrics hydrated.
    assert len(calls) == 1
    assert calls[0].organization_id == str(organization.id)
    assert calls[0].scope == [str(project.id)]
    assert calls[0].empty_scope is False
    assert UI_METRIC_COLUMNS <= calls[0].requested_columns


@pytest.mark.django_db
def test_other_project_users_absent(
    key_client,  # noqa: F811
    organization,
    workspace,
    project,
):
    sibling = _project(organization, workspace, "Public Users Other")
    foreign = _other_org_project("Public Users Foreign")
    mine = _row(project, "mine", INSIDE)
    rows = (
        mine,
        _row(sibling, "sibling", INSIDE + timedelta(seconds=1)),
        _row(foreign, "foreign", INSIDE + timedelta(seconds=2)),
    )

    with _users(*rows) as calls:
        body = _ok(_get(key_client, project, **_window()))
        sibling_body = _ok(_get(key_client, sibling, **_window()))

    assert _ids(body) == [mine["end_user_id"]]
    assert [row["user_id"] for row in sibling_body["data"]] == ["sibling"]
    assert [call.scope for call in calls] == [[str(project.id)], [str(sibling.id)]]


@pytest.mark.django_db
def test_window_is_half_open_and_newest_activity_first(
    key_client,  # noqa: F811
    project,
):
    at_from = _row(project, "at-from", FROM)
    late = _row(project, "late", TO - timedelta(seconds=1))
    before = _row(project, "before", FROM - timedelta(seconds=1))
    at_to = _row(project, "at-to", TO)

    with _users(at_from, late, before, at_to) as calls:
        body = _ok(_get(key_client, project, **_window()))

    assert [row["user_id"] for row in body["data"]] == ["late", "at-from"]
    assert calls[0].window == (_naive(FROM), _naive(TO))


@pytest.mark.django_db
def test_cursor_pages_without_overlap(
    key_client,  # noqa: F811
    project,
):
    tie = INSIDE + timedelta(seconds=10)
    rows = [_row(project, f"user-{n}", INSIDE + timedelta(seconds=n)) for n in range(3)]
    # Two users last active at the same instant are still ordered, by id; two
    # users with no recorded activity sort last.
    rows += [_row(project, "tie-a", tie), _row(project, "tie-b", tie)]
    rows += [_row(project, "quiet-a", None), _row(project, "quiet-b", None)]
    expected = [row["end_user_id"] for row in _manager_order(rows)]

    with _users(*rows) as calls:
        ids, cursor, pages = [], None, 0
        while True:
            params = _window(limit=2, **({"cursor": cursor} if cursor else {}))
            body = _ok(_get(key_client, project, **params))
            assert len(body["data"]) <= 2
            assert body["has_more"] == (body["next_cursor"] is not None)
            ids += _ids(body)
            pages += 1
            cursor = body["next_cursor"]
            if not cursor:
                break
            assert pages < 10, "pagination did not terminate"

        assert ids == expected
        assert len(set(ids)) == len(ids)
        assert pages == 4
        assert [call.page_size for call in calls] == [2, 2, 2, 2]
        assert calls[0].cursor is None
        assert [call.cursor.seen_rows for call in calls[1:]] == [2, 4, 6]

        # A cursor belongs to its query: another window refuses it.
        first = _ok(_get(key_client, project, **_window(limit=2)))
        other = _get(
            key_client,
            project,
            **{
                "from": _iso(FROM - timedelta(hours=1)),
                "to": _iso(TO),
                "limit": 2,
                "cursor": first["next_cursor"],
            },
        )
        assert other.status_code == status.HTTP_400_BAD_REQUEST, other.content
        assert other.json()["code"] == "cursor_mismatch"


@pytest.mark.django_db
def test_default_limit_and_limit_bounds(
    key_client,  # noqa: F811
    project,
):
    rows = [_row(project, f"user-{n}", INSIDE + timedelta(seconds=n)) for n in range(3)]

    with _users(*rows) as calls:
        body = _ok(_get(key_client, project, **_window()))
        assert len(body["data"]) == 3
        assert calls[0].page_size == 50
        for limit in (0, 101, "many"):
            response = _get(key_client, project, **_window(limit=limit))
            assert response.status_code == status.HTTP_400_BAD_REQUEST, (
                limit,
                response.content,
            )
        _ok(_get(key_client, project, **_window(limit=100)))
        assert calls[-1].page_size == 100


@pytest.mark.django_db
def test_garbage_cursor_400_invalid_cursor(
    key_client,  # noqa: F811
    project,
):
    with _users(_row(project, "alice", INSIDE)):
        response = _get(key_client, project, **_window(cursor="not-a-cursor"))

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert response.json()["code"] == "invalid_cursor"


@pytest.mark.django_db
def test_cursor_from_another_project_refused(
    key_client,  # noqa: F811
    organization,
    workspace,
    project,
):
    sibling = _project(organization, workspace, "Public Users Cursor Sibling")
    rows = [_row(sibling, f"user-{n}", INSIDE + timedelta(seconds=n)) for n in range(3)]
    rows.append(_row(project, "alice", INSIDE))

    with _users(*rows):
        page = _ok(_get(key_client, sibling, **_window(limit=2)))
        assert page["next_cursor"]
        # Same window and page size: only the project differs.
        response = _get(
            key_client, project, **_window(limit=2, cursor=page["next_cursor"])
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert response.json()["code"] == "cursor_mismatch"


@pytest.mark.django_db
def test_degraded_page_is_flagged(
    key_client,  # noqa: F811
    project,
):
    rows = [_row(project, f"user-{n}", INSIDE + timedelta(seconds=n)) for n in range(3)]

    with _users(*rows, degraded=True):
        body = _ok(_get(key_client, project, **_window(limit=2)))

    assert body["degraded"] is True
    assert body["has_more"] is True
    assert body["next_cursor"]


# ---------------------------------------------------------------------------
# bounded reads
# ---------------------------------------------------------------------------
#
# These run the manager's real page read against a ClickHouse double installed
# as its ``V2AnalyticsQueryService``. The double answers every statement with
# the same user rows (each row carries every column any of the page's
# statements reads) and records, per statement, the read it belongs to and the
# server execution cap it was sent with.

WALL_MS = 30_000
FLOOR_MS = 25


class _Clock:
    """A monotonic clock the tests move by hand (seconds, like the real one)."""

    def __init__(self):
        self.now = 1_000.0

    def monotonic(self):
        return self.now

    def advance(self, ms):
        self.now += ms / 1000


class _Statements:
    """A ClickHouse service double for ``UsersListManager``.

    ``phase`` names the manager read a statement is sent from (set by
    ``_bounded``); ``candidate_cost_ms`` moves ``clock`` after each statement
    of the candidate read, as a slow scan would.
    """

    def __init__(self, rows=(), failure=None, clock=None, candidate_cost_ms=0):
        self.rows = [dict(row) for row in rows]
        self.failure = failure
        self.clock = clock
        self.candidate_cost_ms = candidate_cost_ms
        self.phase = "other"
        self.sent = []

    def __call__(self):
        return self

    @property
    def caps(self):
        return [cap for _phase, cap in self.sent]

    @property
    def phases(self):
        return {phase for phase, _cap in self.sent}

    def execute_ch_query(
        self,
        query,
        params=None,
        timeout_ms=None,
        settings=None,
        *,
        server_execution_cap_ms=None,
    ):
        self.sent.append((self.phase, server_execution_cap_ms))
        if self.failure is not None:
            raise self.failure
        if self.phase == "candidates" and self.clock is not None:
            self.clock.advance(self.candidate_cost_ms)
        return SimpleNamespace(data=[dict(row) for row in self.rows])


def _ch_users(project, count):
    """``count`` users as ClickHouse returns them, newest activity first."""
    first_seen = _naive(FROM - timedelta(days=30))
    return [
        {
            "end_user_id": str(uuid.uuid4()),
            "user_id": f"user-{n}",
            "user_id_type": "email",
            "user_id_hash": "",
            "project_id": str(project.id),
            "activated_at": first_seen,
            "last_active": _naive(INSIDE - timedelta(seconds=n)),
            "total_cost": 0.5,
            "known_cost_fact_count": 2,
            "unknown_cost_fact_count": 0,
            "total_tokens": 10,
            "input_tokens": 6,
            "output_tokens": 4,
            "num_traces": 2,
            "num_sessions": 1,
            "avg_session_duration": 3.5,
            "avg_trace_latency": 120.0,
            "num_llm_calls": 2,
            "num_guardrails_triggered": 0,
            "num_active_days": 1,
            "num_traces_with_errors": 0,
            "bool_eval_pass_rate": 50.0,
            "avg_output_float": None,
            "not_assessed_count": 0,
        }
        for n in range(count)
    ]


def _phase(statements, name, original):
    def run(manager, *args, **kwargs):
        outer = statements.phase
        statements.phase = name
        try:
            return original(manager, *args, **kwargs)
        finally:
            statements.phase = outer

    return run


@contextmanager
def _bounded(statements, clock=None):
    """Serve the manager's statements from ``statements``, phase by phase."""
    reads = {
        "_read_dimension_candidates": "candidates",
        "_read_page_metrics": "metrics",
        "_read_evals": "evals",
    }
    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "tracer.services.users_list_manager.V2AnalyticsQueryService",
                statements,
            )
        )
        for method, name in reads.items():
            stack.enter_context(
                patch.object(
                    UsersListManager,
                    method,
                    autospec=True,
                    side_effect=_phase(
                        statements, name, getattr(UsersListManager, method)
                    ),
                )
            )
        if clock is not None:
            stack.enter_context(
                patch(
                    "tracer.services.clickhouse.read_budget.time",
                    SimpleNamespace(monotonic=clock.monotonic),
                )
            )
        yield statements


def _walls(settings, wall_ms=WALL_MS):
    settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS = wall_ms
    settings.EXACT_GRAPH_MIN_REMAINING_MS = FLOOR_MS


def _eval_config(organization, workspace, project):
    template = make_template(organization=organization, workspace=workspace)
    return make_config(project=project, template=template, name="Pass rate")


@pytest.mark.django_db
def test_every_statement_carries_a_server_execution_cap(
    key_client,  # noqa: F811
    organization,
    workspace,
    project,
    settings,
):
    _walls(settings)
    _eval_config(organization, workspace, project)
    rows = _ch_users(project, 1)

    with _bounded(_Statements(rows)) as statements:
        body = _ok(_get(key_client, project, **_window()))

    assert _ids(body) == [rows[0]["end_user_id"]]
    assert body["data"][0]["session_count"] == 1
    assert body["data"][0]["eval_pass_rate"] == 50.0
    # The candidate read, the page metrics and the eval pass rate all ran,
    # and every statement asked the server to stop inside the wall.
    assert {"candidates", "metrics", "evals"} <= statements.phases
    assert all(cap is not None and 0 < cap <= WALL_MS for cap in statements.caps), (
        statements.sent
    )


@pytest.mark.django_db
def test_users_view_statements_carry_no_cap(
    auth_client,
    organization,
    workspace,
    project,
):
    _eval_config(organization, workspace, project)
    rows = _ch_users(project, 1)

    with _bounded(_Statements(rows)) as statements:
        response = auth_client.get(
            "/tracer/users/",
            {"project_id": str(project.id), "cursor_mode": "true", "page_size": 25},
        )

    assert response.status_code == status.HTTP_200_OK, response.content
    table = response.json()["result"]["table"]
    assert [row["end_user_id"] for row in table] == [rows[0]["end_user_id"]]
    # The Observe Users view passes no read wall: its statements go out exactly
    # as before, with no server execution cap.
    assert {"candidates", "metrics", "evals"} <= statements.phases
    assert statements.caps and all(cap is None for cap in statements.caps), (
        statements.sent
    )


@pytest.mark.django_db
def test_refill_stopped_by_the_wall_returns_the_rows_degraded(
    key_client,  # noqa: F811
    project,
    settings,
):
    _walls(settings)
    clock = _Clock()
    # A first batch of 25 users and more behind it; the candidate scan uses up
    # the wall but for the enrichment reserve, so the refill must not start.
    rows = _ch_users(project, 26)
    statements = _Statements(rows, clock=clock, candidate_cost_ms=11_000)

    with (
        patch("tracer.services.users_list_manager.USER_LIST_PAGE_WALL_MS", 60_000),
        _bounded(statements, clock=clock),
    ):
        body = _ok(_get(key_client, project, **_window()))

    assert _ids(body) == [row["end_user_id"] for row in rows[:25]]
    assert body["degraded"] is True
    assert body["has_more"] is True
    assert body["next_cursor"]
    # One candidate read (its scan and its survivor remap), then the page
    # metrics inside what the wall kept back for them.
    assert [phase for phase, _cap in statements.sent].count("candidates") == 2
    assert "metrics" in statements.phases
    assert all(cap is not None and cap > 0 for cap in statements.caps)


@pytest.mark.django_db
def test_first_batch_out_of_wall_answers_503(
    key_client,  # noqa: F811
    project,
    settings,
):
    _walls(settings)
    clock = _Clock()
    statements = _Statements(
        _ch_users(project, 3), clock=clock, candidate_cost_ms=WALL_MS + 1_000
    )

    with _bounded(statements, clock=clock):
        response = _get(key_client, project, **_window())

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, response.content
    assert response.json()["code"] == "service_unavailable"
    # The scan ran out the wall: its remap was never sent, nor anything after.
    assert statements.sent == [("candidates", WALL_MS)]


@pytest.mark.django_db
def test_spent_read_wall_answers_503(
    key_client,  # noqa: F811
    project,
    settings,
):
    # A wall below the per-statement floor: no statement may be sent.
    _walls(settings, wall_ms=1)

    with _bounded(_Statements()) as statements:
        response = _get(key_client, project, **_window())

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, response.content
    assert response.json()["code"] == "service_unavailable"
    assert statements.sent == []


@pytest.mark.django_db
def test_server_timeout_answers_503(
    key_client,  # noqa: F811
    project,
    settings,
):
    _walls(settings)
    statements = _Statements(
        failure=ReadDeadlineExceeded("ClickHouse statement exceeded its execution cap")
    )

    with _bounded(statements):
        response = _get(key_client, project, **_window())

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, response.content
    assert response.json()["code"] == "service_unavailable"
    assert statements.caps and statements.caps[0] is not None


# ---------------------------------------------------------------------------
# validation
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    "params",
    [
        {},
        {"from": _iso(FROM)},
        {"to": _iso(TO)},
        {"from": _iso(TO), "to": _iso(FROM)},
        {"from": _iso(TO), "to": _iso(TO)},
        {"from": _iso(TO - timedelta(days=91)), "to": _iso(TO)},
        {"from": "yesterday", "to": _iso(TO)},
    ],
    ids=["none", "no-to", "no-from", "reversed", "empty", "over-90-days", "bad-date"],
)
def test_missing_or_oversized_window_400(
    key_client,  # noqa: F811
    project,
    params,
):
    with _users(_row(project, "alice", INSIDE)) as calls:
        response = _get(key_client, project, **params)

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert response.json()["status"] is False
    assert calls == []


@pytest.mark.django_db
def test_ninety_day_window_allowed(
    key_client,  # noqa: F811
    project,
):
    start = TO - timedelta(days=90)

    with _users(_row(project, "alice", INSIDE)) as calls:
        body = _ok(_get(key_client, project, **{"from": _iso(start), "to": _iso(TO)}))

    assert [row["user_id"] for row in body["data"]] == ["alice"]
    assert calls[0].window == (_naive(start), _naive(TO))


@pytest.mark.django_db
@pytest.mark.parametrize(
    "field",
    ["search", "filters", "sort_params", "project_id", "page_size", "user"],
)
def test_unknown_query_field_400(
    key_client,  # noqa: F811
    project,
    field,
):
    with _users(_row(project, "alice", INSIDE)) as calls:
        response = _get(key_client, project, **_window(**{field: "1"}))

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert response.json()["status"] is False
    assert calls == []


# ---------------------------------------------------------------------------
# access
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_cross_org_project_404_before_validation(
    key_client,  # noqa: F811
    organization,
    user,
    project,
):
    foreign = _other_org_project("Public Users Foreign 404")
    hidden_workspace = Workspace.no_workspace_objects.create(
        name="Hidden Users Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    hidden = _project(organization, hidden_workspace, "Hidden Users")
    missing = SimpleNamespace(id=uuid.uuid4())
    rows = (
        _row(project, "mine", INSIDE),
        _row(foreign, "foreign", INSIDE),
        _row(hidden, "hidden", INSIDE),
    )

    with _users(*rows) as calls:
        # The key's own project answers, so the 404s below are about scope.
        mine = _ok(_get(key_client, project, **_window()))
        assert [row["user_id"] for row in mine["data"]] == ["mine"]
        reads = len(calls)

        for target in (foreign, hidden, missing):
            # Not found comes first: a valid window, no window at all, or an
            # unknown field all answer 404, so the query never reveals the
            # project, and nothing is read.
            for params in (_window(), {}, _window(search="1")):
                response = _get(key_client, target, **params)
                assert response.status_code == status.HTTP_404_NOT_FOUND, (
                    target,
                    params,
                    response.content,
                )
                assert response.json()["code"] == "not_found"

        assert len(calls) == reads


@pytest.mark.django_db
def test_request_without_key_refused(api_client, project):
    with _users(_row(project, "alice", INSIDE)) as calls:
        response = _get(api_client, project, **_window())

    assert response.status_code in (
        status.HTTP_401_UNAUTHORIZED,
        status.HTTP_403_FORBIDDEN,
    ), response.content
    assert calls == []


@pytest.mark.django_db
def test_read_scoped_key_reads_and_cannot_write(
    api_client,
    organization,
    user,
    project,
):
    key, secret = _new_key(organization, user, name="Read-only users key")
    OrgApiKey._base_manager.filter(pk=key.pk).update(scope="observe:read")
    client = _client_for(type(api_client), key, secret)
    alice = _row(project, "alice", INSIDE)

    with _users(alice):
        body = _ok(_get(client, project, **_window()))
        # Read-only stays read-only on this route too.
        post = client.post(_url(project), {}, format="json")

    assert _ids(body) == [alice["end_user_id"]]
    assert post.status_code in (
        status.HTTP_403_FORBIDDEN,
        status.HTTP_405_METHOD_NOT_ALLOWED,
    ), post.content


@pytest.mark.django_db
def test_viewer_key_can_read(organization, workspace, user, project):
    viewer = _person(organization, workspace, Level.VIEWER, Level.WORKSPACE_VIEWER)
    key = _mint(viewer, organization, workspace)
    alice = _row(project, "alice", INSIDE)

    with _users(alice):
        body = _ok(_get(key.client, project, **_window()))

    assert _ids(body) == [alice["end_user_id"]]


@pytest.mark.django_db
def test_read_failure_answers_sanitized_error(
    key_client,  # noqa: F811
    project,
):
    with patch.object(
        UsersListManager,
        "_read_cursor_page",
        autospec=True,
        side_effect=TimeoutError("read timed out"),
    ):
        response = _get(key_client, project, **_window())

    assert response.status_code in (
        status.HTTP_500_INTERNAL_SERVER_ERROR,
        status.HTTP_503_SERVICE_UNAVAILABLE,
    ), response.content
    body = response.json()
    assert body["status"] is False
    assert "read timed out" not in response.content.decode()
