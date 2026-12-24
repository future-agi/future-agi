"""The two session lists read the sessions of one page, with the values of a full read."""

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from accounts.models import Organization
from accounts.models.workspace import Workspace
from agentcc.models import AgentccRequestLog, AgentccSession
from agentcc.views.session import AgentccSessionViewSet

T0 = datetime(2026, 12, 1, 12, tzinfo=UTC)
LOG_SESSIONS = "/agentcc/request-logs/sessions/"
SESSIONS = "/agentcc/sessions/"

pytestmark = [pytest.mark.integration, pytest.mark.api]


@pytest.fixture
def other_workspace(organization, user):
    return Workspace.objects.create(
        name="Other workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


@pytest.fixture
def other_organization(db):
    return Organization.objects.create(name="Other organization")


def _log(organization, session_id, *, minutes=0, unpriced=False, **fields):
    values = {
        "model": "gpt-4o",
        "provider": "openai",
        "started_at": T0 - timedelta(minutes=minutes),
        "metadata": {"cost_source": "unpriced"} if unpriced else {},
    } | fields
    # In bulk, as ingestion does: a single save would set the current workspace.
    AgentccRequestLog.no_workspace_objects.bulk_create(
        [AgentccRequestLog(organization=organization, session_id=session_id, **values)]
    )


def _session(organization, session_id, workspace=None):
    session = AgentccSession(
        organization=organization, session_id=session_id, workspace=workspace
    )
    AgentccSession.no_workspace_objects.bulk_create([session])
    return session


def _add_mixed_logs(organization, workspace, other_workspace, other_organization):
    """Ties on every sort key, unpriced and free requests, and rows to leave out."""
    _log(organization, "mixed", minutes=1, cost="0.3", total_tokens=10, latency_ms=100)
    _log(
        organization,
        "mixed",
        minutes=9,
        cost="0.2",
        total_tokens=5,
        latency_ms=101,
        model="claude-3",
        provider="anthropic",
        workspace=workspace,
        is_error=True,
    )
    _log(organization, "mixed", minutes=3, unpriced=True, workspace=other_workspace)
    _log(organization, "unpriced", minutes=2, unpriced=True, total_tokens=7)
    _log(organization, "free", minutes=2, workspace=workspace)
    _log(organization, "never-started", started_at=None, cost="0.5", latency_ms=3)
    # Stored in reverse, so that the order of a tie is not the order of storage.
    for number in reversed(range(12)):
        _log(organization, f"tie-{number:02}", minutes=5, cost="0.1", latency_ms=20)

    _log(organization, "")
    _log(organization, "mixed", cost="7", deleted=True)
    _log(other_organization, "mixed", cost="9", total_tokens=900, latency_ms=900)


def _expected_log_sessions(organization, ordering):
    """The answer of the log sessions page, computed from the rows one by one."""
    logs = defaultdict(list)
    for log in AgentccRequestLog.no_workspace_objects.filter(
        organization=organization
    ).exclude(session_id=""):
        logs[log.session_id].append(log)

    sessions = []
    for session_id, rows in logs.items():
        priced = [r for r in rows if r.metadata.get("cost_source") != "unpriced"]
        started = [r.started_at for r in rows if r.started_at]
        sessions.append(
            {
                "session_id": session_id,
                "request_count": len(rows),
                "priced_request_count": len(priced),
                "unpriced_request_count": len(rows) - len(priced),
                "total_cost": sum(r.cost for r in priced) if priced else None,
                "total_tokens": sum(r.total_tokens for r in rows),
                "avg_latency": pytest.approx(
                    sum(r.latency_ms for r in rows) / len(rows)
                ),
                "first_request_at": min(started, default=None),
                "last_request_at": max(started, default=None),
                "error_count": sum(r.is_error for r in rows),
                "models": sorted({r.model for r in rows}),
                "providers": sorted({r.provider for r in rows}),
            }
        )

    # Postgres sorts a session without a start time as the newest one. The view
    # puts a session without a cost last in both directions.
    never = datetime.max.replace(tzinfo=UTC)
    sessions.sort(key=lambda s: s["session_id"])
    if ordering.endswith("total_cost"):
        sessions.sort(key=lambda s: s["last_request_at"] or never, reverse=True)
        sign = -1 if ordering.startswith("-") else 1
        sessions.sort(
            key=lambda s: (s["total_cost"] is None, sign * (s["total_cost"] or 0))
        )
    elif ordering.endswith("request_count"):
        sessions.sort(
            key=lambda s: s["request_count"], reverse=ordering.startswith("-")
        )
    else:
        sessions.sort(
            key=lambda s: s["last_request_at"] or never,
            reverse=ordering.startswith("-"),
        )
    return sessions


def _parsed(row):
    """A row of the answer with its amounts and times as Python values."""
    cost = row["total_cost"]
    return row | {
        "total_cost": None if cost is None else Decimal(str(cost)),
        **{
            field: row[field] and datetime.fromisoformat(row[field])
            for field in ("first_request_at", "last_request_at")
        },
    }


@pytest.mark.parametrize(
    "ordering",
    [
        "last_request_at",
        "-last_request_at",
        "request_count",
        "-request_count",
        "total_cost",
        "-total_cost",
    ],
)
def test_log_sessions_pages_join_to_the_full_ordered_list(
    auth_client, organization, workspace, other_workspace, other_organization, ordering
):
    _add_mixed_logs(organization, workspace, other_workspace, other_organization)
    expected = _expected_log_sessions(organization, ordering)

    listed = []
    for page in range(1, 5):
        response = auth_client.get(
            LOG_SESSIONS, {"ordering": ordering, "limit": 4, "page": page}
        )
        assert response.status_code == 200, response.content
        assert response.json()["count"] == 16
        listed += [_parsed(row) for row in response.json()["results"]]

    assert listed == expected


def test_log_sessions_read_only_the_rows_of_the_page(auth_client, organization):
    for number in range(9):
        _log(organization, f"session-{number}", minutes=number)

    with CaptureQueriesContext(connection) as queries:
        response = auth_client.get(LOG_SESSIONS, {"limit": 2, "page": 2})

    assert [r["session_id"] for r in response.json()["results"]] == [
        "session-2",
        "session-3",
    ]
    statements = [q["sql"] for q in queries if "agentcc_request_log" in q["sql"]]
    rows_read = []
    with connection.cursor() as cursor:
        for statement in statements:
            cursor.execute(statement)
            rows_read.append(len(cursor.fetchall()))
    assert rows_read == [1, 2, 2]  # the count, the ids of the page, its sessions
    # Only the last statement computes more than the sort key.
    assert ["ARRAY_AGG" in statement for statement in statements] == [
        False,
        False,
        True,
    ]


def _add_sessions(organization, workspace, numbers):
    for number in numbers:
        session_id = f"session-{number}"
        _session(organization, session_id, workspace if number % 2 else None)
        _log(organization, session_id, workspace=workspace, latency_ms=number)


def test_session_list_query_count_does_not_grow_with_the_rows(
    auth_client, organization, workspace
):
    def queries_for(rows):
        with CaptureQueriesContext(connection) as queries:
            response = auth_client.get(SESSIONS, {"limit": 50})
        assert len(response.json()["results"]) == rows
        return len(queries)

    _add_sessions(organization, workspace, range(2))
    few = queries_for(2)
    _add_sessions(organization, workspace, range(2, 12))

    assert queries_for(12) == few


def test_session_list_stats_are_those_of_each_session(
    auth_client, organization, workspace, other_workspace, other_organization
):
    _add_mixed_logs(organization, workspace, other_workspace, other_organization)
    scopes = {
        "mixed": None,
        "unpriced": None,
        "free": workspace,
        "no-requests": workspace,
        "tie-00": None,
        # Its only request has no workspace, so this session does not count it.
        "tie-01": workspace,
    }
    for session_id, session_workspace in scopes.items():
        _session(organization, session_id, session_workspace)

    response = auth_client.get(SESSIONS, {"limit": 50})

    assert response.status_code == 200, response.content
    listed = {row["session_id"]: row for row in response.json()["results"]}
    assert set(listed) == set(scopes)
    for row in listed.values():
        detail = auth_client.get(f"{SESSIONS}{row['id']}/").json()["result"]
        assert row["stats"] == detail["stats"]
    assert listed["mixed"]["stats"] == {
        "request_count": 3,
        "priced_request_count": 2,
        "unpriced_request_count": 1,
        "total_tokens": 15,
        "total_cost": 0.5,
        "avg_latency_ms": 67.0,
    }
    assert listed["unpriced"]["stats"]["total_cost"] is None
    assert listed["free"]["stats"]["total_cost"] == 0
    assert listed["no-requests"]["stats"]["total_cost"] == 0
    assert listed["tie-01"]["stats"]["request_count"] == 0


def test_page_stats_equal_the_stats_of_each_session_in_every_scope(
    organization, workspace, other_workspace, other_organization
):
    _add_mixed_logs(organization, workspace, other_workspace, other_organization)
    # "free" has a request in the other workspace too: it is not this session's.
    _log(organization, "free", workspace=other_workspace, cost="4", latency_ms=40)
    _log(organization, "elsewhere", workspace=other_workspace, cost="2", latency_ms=1)
    _log(organization, "elsewhere", workspace=workspace, cost="3", latency_ms=2)
    sessions = [
        _session(owner, session_id, session_workspace)
        for owner, session_workspace, session_id in (
            (organization, None, "mixed"),
            (other_organization, None, "mixed"),
            (organization, workspace, "free"),
            (organization, other_workspace, "elsewhere"),
            (organization, None, "unpriced"),
            (organization, workspace, "no-requests"),
            (organization, None, ""),
        )
    ]
    view = AgentccSessionViewSet()

    page_stats = view._get_page_stats(sessions)

    assert page_stats == {
        session.pk: view._get_session_stats(session) for session in sessions
    }
    assert [page_stats[session.pk]["request_count"] for session in sessions] == [
        3,
        1,
        1,
        1,
        1,
        0,
        0,
    ]
