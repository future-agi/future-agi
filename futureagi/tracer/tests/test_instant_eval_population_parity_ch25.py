"""Live ClickHouse 25: for the same filters and window, the population an
Instant eval run (or an Insights report) reads equals the view's own total.

Traces, spans and sessions are compared with the count statement their list
builder runs for an exact page total. Users are compared with the Users list
itself: its numbered page total when its statement decides every filter, and
every user its cursor pages publish when it decides some per user. Both sides
also equal the seeded truth, so a shared mistake can't pass.

Runs on a lane database carrying the deployed schema (``_users_live_ch``).
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from django.core.cache import cache

from tracer.models.insights import InsightRun, InsightUnit
from tracer.models.trace import TraceOverlay
from tracer.services import instant_eval_rows as rows_service
from tracer.services import instant_eval_users as users_service
from tracer.services.clickhouse import exact_graph_reads
from tracer.services.clickhouse.list_cursor import ListCursor
from tracer.services.clickhouse.v2.dispatch import get_v2_class
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
from tracer.services.users_list_manager import UsersListManager
from tracer.tests._users_live_ch import lane_client

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

WINDOW_START = datetime(2026, 8, 3, tzinfo=UTC)
WINDOW_END = WINDOW_START + timedelta(days=3)
WINDOW = {
    "column_id": "created_at",
    "filter_config": {
        "filter_type": "datetime",
        "filter_op": "between",
        "filter_value": [
            WINDOW_START.isoformat().replace("+00:00", "Z"),
            WINDOW_END.isoformat().replace("+00:00", "Z"),
        ],
    },
}
ERRORED = {
    "column_id": "status",
    "filter_config": {
        "col_type": "SYSTEM_METRIC",
        "filter_type": "text",
        "filter_op": "equals",
        "filter_value": "ERROR",
    },
}
CLAUDE = {
    "column_id": "model",
    "filter_config": {
        "col_type": "SYSTEM_METRIC",
        "filter_type": "text",
        "filter_op": "equals",
        "filter_value": "claude-3",
    },
}


def _more_than(column_id, value):
    return {
        "column_id": column_id,
        "filter_config": {
            "filter_type": "number",
            "filter_op": "greater_than",
            "filter_value": value,
        },
    }


def _hash_filter(op, value=None):
    config = {"filter_type": "text", "filter_op": op, "col_type": "SYSTEM_METRIC"}
    if value is not None:
        config["filter_value"] = value
    return {"column_id": "user_id_hash", "filter_config": config}


@pytest.fixture
def ch_client():
    with lane_client() as client:
        yield client


@pytest.fixture
def seeded(ch_client, observe_project):
    """Four users active in the window and one only before it:

    ======  ========  ======  =================================
    user    sessions  traces  notes
    ======  ========  ======  =================================
    U1      3         6
    U2      1         1       its trace errored
    U3      2         2       its LLM calls ran on claude-3
    U4      1         3
    U5      1         2       five days before the window
    ======  ========  ======  =================================

    plus one trace with no user or session. Each trace is a root span and one
    LLM span under it.
    """
    project = observe_project.id
    users = {name: uuid.uuid4() for name in ("U1", "U2", "U3", "U4", "U5")}
    layout = {
        "U1": ([2, 2, 2], {}),
        "U2": ([1], {"status": "ERROR"}),
        "U3": ([1, 1], {"model": "claude-3"}),
        "U4": ([3], {}),
        "U5": ([2], {"days": -5}),
    }
    rows = []
    hour = 0

    def trace(user, session, *, status="OK", model="gpt-4o", days=0):
        nonlocal hour
        hour += 1
        start = WINDOW_START + timedelta(days=days, hours=hour)
        trace_id = str(uuid.uuid4())
        for kind, parent, span_model in (
            ("agent", "", ""),
            ("llm", f"{trace_id}-root", model),
        ):
            rows.append(
                {
                    "project_id": project,
                    "observation_type": kind,
                    "service_name": "svc",
                    "start_time": start,
                    "end_time": start + timedelta(seconds=2),
                    "trace_id": trace_id,
                    "id": f"{trace_id}-{'root' if not parent else 'llm'}",
                    "parent_span_id": parent,
                    "name": kind,
                    "trace_session_id": session,
                    "end_user_id": user,
                    "latency_ms": 2000,
                    "status": status,
                    "model": span_model,
                    "cost": 0.01,
                    "total_tokens": 10,
                    "prompt_tokens": 6,
                    "completion_tokens": 4,
                }
            )

    for name, (traces_per_session, extra) in layout.items():
        for count in traces_per_session:
            session = uuid.uuid4()
            for _ in range(count):
                trace(users[name], session, **extra)
    trace(None, None)

    columns = list(rows[0])
    ch_client.execute(
        f"INSERT INTO spans ({', '.join(columns)}) VALUES",
        [tuple(row[c] for c in columns) for row in rows],
    )
    ch_client.execute(
        "INSERT INTO end_users (project_id, end_user_id, organization_id, "
        "user_id, user_id_type, first_seen) VALUES",
        [
            (
                project,
                user,
                observe_project.organization_id,
                f"user-{name}",
                "string",
                WINDOW_START - timedelta(days=10),
            )
            for name, user in users.items()
        ],
    )
    try:
        yield {name: str(user) for name, user in users.items()}
    finally:
        for table in ("spans", "end_users"):
            ch_client.execute(
                f"ALTER TABLE {table} DELETE WHERE project_id = %(project)s "
                "SETTINGS mutations_sync = 2",
                {"project": project},
            )


def _list_total(query_type: str, project_id: str, filters: list[dict]) -> int:
    """The total a list page reports on its exact path: its builder's count."""
    builder = get_v2_class(query_type)(project_id=project_id, filters=filters)
    builder.build()
    sql, params = builder.build_count_query()
    rows = V2AnalyticsQueryService().execute_ch_query(sql, params).data
    return int(rows[0]["total"]) if rows else 0


def _users_manager(project, filters):
    return UsersListManager(
        organization_id=str(project.organization_id),
        allowed_project_ids=[str(project.id)],
        project_id=str(project.id),
        filters=filters,
        requested_columns=[],
    )


USERS = "/tracer/users/"


def _users_page(client, project, filters, **params):
    response = client.get(
        USERS,
        {
            "project_id": str(project.id),
            "filters": json.dumps(filters),
            "page_size": 50,
            **params,
        },
    )
    assert response.status_code == 200, response.content
    return response.json()["result"]


def _users_listed_over_http(client, project, filters) -> set[str]:
    """Every user the Users view's cursor pages publish, as the page asks."""
    listed: set[str] = set()
    cursor = None
    while True:
        page = _users_page(
            client,
            project,
            filters,
            page_size=2,
            cursor_mode="true",
            **({"cursor": cursor} if cursor else {}),
        )
        listed.update(str(r["end_user_id"]) for r in page["table"])
        cursor = page.get("next_cursor")
        if not cursor:
            return listed


def _users_listed(project, filters) -> set[str]:
    """Every user the Users list's cursor pages publish."""
    listed: set[str] = set()
    cursor = None
    while True:
        read = _users_manager(project, filters).list_cursor_payload(
            page_size=2, cursor=cursor
        )
        listed.update(str(r["end_user_id"]) for r in read.payload["table"])
        if not read.has_more:
            return listed
        cursor = ListCursor(
            window_start=read.window_start,
            window_end=read.window_end,
            order=tuple(read.checkpoint_order),
            seen_rows=read.seen_rows,
        )


@pytest.mark.parametrize(
    ("unit", "query_type", "extra", "truth"),
    [
        ("traces", "TRACE_LIST", [], 13),
        ("traces", "TRACE_LIST", [ERRORED], 1),
        ("spans", "SPAN_LIST", [], 26),
        ("spans", "SPAN_LIST", [CLAUDE], 2),
        ("sessions", "SESSION_LIST", [], 7),
    ],
)
def test_traces_spans_and_sessions_equal_their_lists_total(
    seeded, observe_project, unit, query_type, extra, truth
):
    project_id = str(observe_project.id)
    filters = [WINDOW, *extra]
    population = users_service.count_view(project_id, unit, filters)
    assert population.count == _list_total(query_type, project_id, filters) == truth
    picked = users_service.pick_view(
        project_id, unit, population.filters, n=100, after=None
    )
    assert len(picked) == truth


def _created(op, start_hour, end_hour):
    """A date filter between two times, given in hours from WINDOW_START."""
    return {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": op,
            "filter_value": [
                (WINDOW_START + timedelta(hours=hour)).isoformat()
                for hour in (start_hour, end_hour)
            ],
        },
    }


@pytest.mark.parametrize(
    ("filters", "truth"),
    [
        # The seeded traces start on the hour: those of hours 2 to 10.
        ([_created("between", 1.5, 10.5)], 9),
        # Inside hour 2, after the trace that starts it.
        ([_created("between", 2.25, 2.75)], 0),
        # Hours 5 and 6 are left out of the same nine.
        ([_created("between", 1.5, 10.5), _created("not_between", 4.5, 6.5)], 7),
    ],
)
def test_traces_in_a_window_off_the_hour_equal_their_lists_total(
    seeded, observe_project, filters, truth
):
    project_id = str(observe_project.id)
    population = users_service.count_view(project_id, "traces", filters)
    assert population.count == truth
    assert _list_total("TRACE_LIST", project_id, filters) == truth
    picked = users_service.pick_view(
        project_id, "traces", population.filters, n=100, after=None
    )
    assert len(picked) == truth


def test_a_trace_deleted_since_it_was_counted_is_left_out(
    seeded, ch_client, observe_project
):
    # Both versions in one insert: the table keeps only the newest, deleted
    # one, and the hourly rollup has counted the live one for good.
    project_id, trace_id = str(observe_project.id), str(uuid.uuid4())
    start = WINDOW_START + timedelta(hours=1)
    ch_client.execute(
        "INSERT INTO spans (project_id, observation_type, service_name, "
        "start_time, trace_id, id, name, is_deleted, _version) VALUES",
        [
            (observe_project.id, "agent", "svc", start, trace_id, "root", "agent", *row)
            for row in ((0, 1), (1, 2))
        ],
    )
    population = users_service.count_view(project_id, "traces", [WINDOW])
    assert population.count == 13
    picked = users_service.pick_view(
        project_id, "traces", population.filters, n=100, after=None
    )
    assert len(picked) == 13 and trace_id not in dict(picked)


@pytest.fixture
def unmerged(seeded, ch_client):
    """``seeded`` on a table whose parts don't merge from here on: every version
    written after this stays a row of its own. Merges start again before
    ``seeded`` cleans up, since they also run its mutations."""
    ch_client.execute("SYSTEM STOP MERGES spans")
    try:
        yield seeded
    finally:
        ch_client.execute("SYSTEM START MERGES spans")


# What a deletion copies of a span (it writes the whole row again).
_COPIED = (
    "project_id, observation_type, service_name, start_time, end_time, trace_id, id, "
    "parent_span_id, name, trace_session_id, end_user_id, latency_ms, status, model, "
    "cost, total_tokens, prompt_tokens, completion_tokens"
)


def _write_again(ch_client, project, trace_ids, *, deleted):
    """A newer version of these traces' spans, in a part of its own: their
    tombstones, or live again after them."""
    ch_client.execute(
        f"INSERT INTO spans ({_COPIED}, is_deleted, _version) "
        f"SELECT {_COPIED}, {int(deleted)}, max(_version) + 1 FROM spans "
        "WHERE project_id = %(project)s AND trace_id IN %(traces)s "
        f"GROUP BY {_COPIED}",
        {"project": project.id, "traces": trace_ids},
    )


def _root_traces(ch_client, project, user):
    rows = ch_client.execute(
        "SELECT DISTINCT trace_id FROM spans WHERE project_id = %(project)s "
        "AND end_user_id = %(user)s AND parent_span_id = '' ORDER BY trace_id",
        {"project": project.id, "user": uuid.UUID(user)},
    )
    return [row[0] for row in rows]


def _counted_and_picked(project, unit, filters=(WINDOW,)):
    """The count of a unit's view, once every way of picking it agrees."""
    project_id, filters = str(project.id), list(filters)
    if unit == "users":
        # A user count is kept for ten minutes; read it again.
        view = users_service._UsersView(project_id, filters, None)
        cache.delete(view.cache_key())
    population = users_service.count_view(project_id, unit, filters, finish=True)
    picked = users_service.pick_view(
        project_id, unit, population.filters, n=100, after=None
    )
    assert len(picked) == population.count
    if unit != "users":
        # A large run picks its rows and their extents in one statement.
        extents = {}
        assert picked == rows_service.pick_rows(
            project_id,
            unit,
            population.filters,
            n=100,
            after=None,
            extents=extents,
            window=(population.date_from, population.date_to),
        )
        assert set(extents) == {rid for rid, _ in picked}
    return population.count, {rid for rid, _ in picked}


def test_ask_counts_and_picks_only_spans_of_bookmarked_traces(
    seeded, ch_client, observe_project
):
    bookmark = {
        "column_id": "trace_bookmarked",
        "filter_config": {
            "filter_type": "boolean",
            "filter_op": "equals",
            "filter_value": True,
        },
    }
    filters = [WINDOW, bookmark]
    assert _counted_and_picked(observe_project, "spans", filters) == (0, set())

    trace_id, _other = _root_traces(ch_client, observe_project, seeded["U3"])
    TraceOverlay.objects.create(
        project_id=observe_project.id, trace_id=trace_id, bookmarked=True
    )
    assert _counted_and_picked(observe_project, "spans", filters) == (
        2,
        {f"{trace_id}-root", f"{trace_id}-llm"},
    )


def test_deleted_rows_are_not_counted_or_picked_before_their_parts_merge(
    unmerged, ch_client, observe_project
):
    def counts():
        return {
            unit: _counted_and_picked(observe_project, unit)[0]
            for unit in ("traces", "spans", "sessions", "users")
        }

    # Nothing deleted: every row the lists hold.
    assert counts() == {"traces": 13, "spans": 26, "sessions": 7, "users": 4}

    # All of U2 (one trace) and U4 (three), and one trace of U1's six: that
    # one's session keeps its other trace.
    u1, resent, u4 = (
        _root_traces(ch_client, observe_project, unmerged[name])
        for name in ("U1", "U2", "U4")
    )
    assert (len(u1), len(resent), len(u4)) == (6, 1, 3)
    gone = [u1[0], *resent, *u4]
    _write_again(ch_client, observe_project, gone, deleted=True)
    # The rows from before the deletion are still there and still say live.
    assert ch_client.execute(
        "SELECT count() FROM spans WHERE project_id = %(project)s "
        "AND trace_id IN %(traces)s AND is_deleted = 0",
        {"project": observe_project.id, "traces": gone},
    ) == [(10,)]
    assert counts() == {"traces": 8, "spans": 16, "sessions": 5, "users": 2}
    _, traces = _counted_and_picked(observe_project, "traces")
    assert not traces & set(gone)
    # A filter reads the same rows: U2's trace was the one that errored.
    for unit in ("traces", "spans"):
        assert _counted_and_picked(observe_project, unit, [WINDOW, ERRORED])[0] == 0

    # Sent again after it was deleted: a newer live version, counted once.
    _write_again(ch_client, observe_project, resent, deleted=False)
    assert counts() == {"traces": 9, "spans": 18, "sessions": 6, "users": 3}
    _, traces = _counted_and_picked(observe_project, "traces")
    assert traces & set(gone) == set(resent)


def test_a_deletion_is_matched_to_its_span_by_the_whole_sort_key(
    unmerged, ch_client, observe_project
):
    """The versions of a span share their hour, not their start, and one span
    id can be stored under two keys."""

    def write(trace_id, minute, *, deleted=0, version=1, service="svc", hour=1):
        # One INSERT a row: a block is deduplicated on insert.
        ch_client.execute(
            "INSERT INTO spans (project_id, observation_type, service_name, "
            "start_time, trace_id, id, name, is_deleted, _version) VALUES",
            [
                (
                    observe_project.id,
                    "agent",
                    service,
                    WINDOW_START + timedelta(hours=hour, minutes=minute),
                    trace_id,
                    f"{trace_id}-root",
                    "agent",
                    deleted,
                    version,
                )
            ],
        )

    late, slid, moved, renamed, both = (str(uuid.uuid4()) for _ in range(5))
    # Its start was corrected past the window's end, and then it was deleted.
    write(late, 20)
    write(late, 50, deleted=1, version=2)
    # It is live, but moved past the window's end inside its hour, which
    # retires the old start under the sort key it keeps.
    write(slid, 20)
    write(slid, 20, deleted=1, version=2)
    write(slid, 50, version=3)
    # Its root moved to another hour, which retires the old key.
    write(moved, 5, hour=0)
    write(moved, 5, hour=0, deleted=1, version=2)
    write(moved, 10, version=3)
    # Stored under two services, one of them retired.
    write(renamed, 15)
    write(renamed, 15, deleted=1, version=2)
    write(renamed, 15, service="other")
    # Stored under two services, both deleted.
    for service in ("svc", "other"):
        write(both, 15, service=service)
        write(both, 15, service=service, deleted=1, version=2)

    window = [_created("between", 0, 1.5)]
    # The window also holds the seeded trace of hour 1 and its two spans.
    count, traces = _counted_and_picked(observe_project, "traces", window)
    assert count == 3 and {moved, renamed} < traces
    count, spans = _counted_and_picked(observe_project, "spans", window)
    assert count == 4
    assert {f"{moved}-root", f"{renamed}-root"} < spans
    # A window that reaches the new start holds the moved trace, once.
    window = [_created("between", 0, 2)]
    count, traces = _counted_and_picked(observe_project, "traces", window)
    assert count == 4 and slid in traces and late not in traces
    count, spans = _counted_and_picked(observe_project, "spans", window)
    assert count == 5 and f"{slid}-root" in spans


def test_users_decided_in_the_lists_statement_equal_its_page_total(
    seeded, observe_project, auth_client
):
    project_id = str(observe_project.id)
    for filters, truth in [
        ([WINDOW], {"U1", "U2", "U3", "U4"}),
        ([WINDOW, _more_than("num_traces", 2)], {"U1", "U4"}),
        # Every seeded user stores the empty hash, which means no hash.
        ([WINDOW, _hash_filter("is_null")], {"U1", "U2", "U3", "U4"}),
        ([WINDOW, _hash_filter("is_not_null")], set()),
    ]:
        assert users_service._UsersView(project_id, filters, None).in_sql
        population = users_service.count_users(project_id, filters)
        listed = _users_manager(observe_project, filters).list_payload(
            page_size=50, current_page=0
        )
        assert population.count == listed["total_count"] == len(truth)
        # The Users view's numbered page reports the same total.
        page = _users_page(auth_client, observe_project, filters, current_page_index=0)
        assert page["total_count"] == population.count
        picked = users_service.pick_users(project_id, filters, n=50, after=None)
        assert (
            {rid for rid, _ in picked}
            == {str(r["end_user_id"]) for r in listed["table"]}
            == {seeded[name] for name in truth}
        )


def test_users_hash_filters_select_the_same_users_on_the_list_and_graph(
    ch_client, seeded, observe_project
):
    project_id = str(observe_project.id)
    # U1 gets a hash; every other user keeps the empty default.
    ch_client.execute(
        "INSERT INTO end_users (project_id, end_user_id, organization_id, "
        "user_id, user_id_type, user_id_hash, first_seen, version) VALUES",
        [
            (
                observe_project.id,
                uuid.UUID(seeded["U1"]),
                observe_project.organization_id,
                "user-U1",
                "string",
                "hash-1",
                WINDOW_START - timedelta(days=10),
                datetime.now(UTC) + timedelta(days=1),
            )
        ],
    )

    def listed(filters):
        payload = _users_manager(observe_project, filters).list_payload(
            page_size=50, current_page=0
        )
        return {str(row["end_user_id"]) for row in payload["table"]}

    def graph(filters):
        sql, params, _ = exact_graph_reads._user_id_membership_sql(
            project_id=project_id,
            filters=filters,
            start_date=WINDOW_START,
            end_date=WINDOW_END,
            all_snapshot_users=True,
        )
        return {str(row[0]) for row in ch_client.execute(sql, params)}

    everyone = {seeded[name] for name in ("U1", "U2", "U3", "U4")}
    assert listed([WINDOW]) == graph([WINDOW]) == everyone
    for op, value, truth in [
        ("is_null", None, everyone - {seeded["U1"]}),
        ("is_not_null", None, {seeded["U1"]}),
        ("not_equals", "hash-1", set()),
    ]:
        filters = [WINDOW, _hash_filter(op, value)]
        assert listed(filters) == graph(filters) == truth, op


def test_users_decided_per_user_equal_every_user_the_list_publishes(
    seeded, observe_project, auth_client
):
    project_id = str(observe_project.id)
    for filters, truth in [
        ([WINDOW, _more_than("num_sessions", 1)], {"U1", "U3"}),
        ([WINDOW, _more_than("avg_trace_latency", 1000)], {"U1", "U2", "U3", "U4"}),
    ]:
        assert not users_service._UsersView(project_id, filters, None).in_sql
        population = users_service.count_users(project_id, filters, finish=True)
        listed = _users_listed(observe_project, filters)
        assert (population.count, population.lower_bound) == (len(listed), False)
        assert _users_listed_over_http(auth_client, observe_project, filters) == listed
        picked = users_service.pick_users(project_id, filters, n=50, after=None)
        assert {rid for rid, _ in picked} == listed == {seeded[n] for n in truth}


def test_each_users_sessions_are_read_inside_the_window(seeded, observe_project):
    sessions = users_service.user_sessions(
        str(observe_project.id),
        [seeded["U1"], seeded["U5"]],
        WINDOW_START,
        WINDOW_END,
    )
    # U1's three sessions; U5's only session is before the window.
    assert len(sessions) == 3


def _user_is(*labels, op="in", unit="sessions"):
    """A User ID filter as a view's filter panel sends it (the Sessions shape
    is the one captured from the browser), or with no property (``unit=None``)
    as older saved views and the Users view carry it."""
    leaf = {
        "column_id": "user_id",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "text",
            "filter_op": op,
            "filter_value": list(labels) if op in ("in", "not_in") else labels[0],
        },
    }
    if unit:
        leaf["property_id"] = f"system_attribute:{unit}:user"
        leaf["display_name"] = "User ID"
    return leaf


@pytest.fixture
def licensed(monkeypatch):
    """Instant eval and Insights served as a licensed install serves them;
    a report's run is recorded, not started on Temporal."""
    from tfc.capabilities import service as capability_service
    from tfc.capabilities.service import CapabilityDecision
    from tracer.views import insights as insight_views

    monkeypatch.setattr(capability_service, "_configured", True)
    monkeypatch.setattr(
        capability_service,
        "check",
        lambda feature_id, **_: CapabilityDecision(allowed=True, feature_id=feature_id),
    )
    monkeypatch.setattr(insight_views, "_start", lambda run: None)
    monkeypatch.setattr(insight_views, "_spend", lambda *a: True)


def _sessions_grid_total(client, project, filters) -> int:
    """The total the Sessions grid itself reports for these filters."""
    response = client.get(
        "/tracer/trace-session/list_sessions/",
        {
            "project_id": str(project.id),
            "filters": json.dumps(filters),
            "page_number": 0,
            "page_size": 50,
        },
    )
    assert response.status_code == 200, response.content
    return int(response.json()["result"]["metadata"]["total_rows"])


@pytest.mark.parametrize(
    ("unit", "user_filter", "truth"),
    [
        ("sessions", _user_is("user-U1"), 3),
        ("sessions", _user_is("user-U1", op="equals"), 3),
        ("sessions", _user_is("user-U1", unit=None), 3),
        ("sessions", _user_is("user-U1", "user-U3"), 5),
        ("sessions", _user_is("user-U1", op="not_in"), 4),
        ("sessions", _user_is("nobody"), 0),
        ("traces", _user_is("user-U1", unit="traces"), 6),
        ("spans", _user_is("user-U3", unit="spans"), 4),
        ("users", _user_is("user-U1", "user-U3", unit=None), 2),
    ],
)
def test_a_view_filtered_by_user_id_counts_and_picks_what_its_grid_shows(
    seeded, observe_project, auth_client, unit, user_filter, truth
):
    """A User ID filter is the users' label, which the spans don't carry.
    Counting and picking a filtered view reads the same rows its grid lists."""
    project_id = str(observe_project.id)
    filters = [WINDOW, user_filter]
    # As a start counts: users to the end, past an estimate's time budget.
    population = users_service.count_view(project_id, unit, filters, finish=True)
    assert (population.count, population.lower_bound) == (truth, False)
    if unit == "sessions":
        assert _sessions_grid_total(auth_client, observe_project, filters) == truth
    picked = users_service.pick_view(
        project_id, unit, population.filters, n=100, after=None
    )
    assert len(picked) == truth


def test_both_estimates_count_a_sessions_view_filtered_by_user_id(
    seeded, observe_project, auth_client, licensed
):
    """What the Ask page and a new Insights report ask first: on a Sessions
    view filtered by User ID, each counts the sessions the grid shows."""
    filters = [WINDOW, _user_is("user-U1")]
    project = str(observe_project.id)
    asked = auth_client.post(
        "/tracer/instant-eval/estimate/",
        {"project_id": project, "unit": "sessions", "filters": filters},
        format="json",
    )
    assert asked.status_code == 200, asked.content
    assert asked.json()["result"]["population"] == 3
    report = auth_client.post(
        "/tracer/insights/estimate/",
        {"project_id": project, "unit": "sessions", "scope": {"filters": filters}},
        format="json",
    )
    assert report.status_code == 200, report.content
    assert report.json()["result"]["population"] == 3


def test_a_report_on_a_sessions_view_filtered_by_user_id_reads_its_sessions(
    seeded, observe_project, auth_client, ch_client, licensed
):
    """Run report on the new-report form's scope: the server counts and draws
    the user's own sessions, as the Sessions grid lists them."""
    response = auth_client.post(
        "/tracer/insights/runs/",
        {
            "project_id": str(observe_project.id),
            "config": {
                "name": "Where is the agent failing?",
                "unit": "sessions",
                "lens": "failures",
                "question": "Where is the agent failing?",
            },
            "scope": {
                "filters": [WINDOW, _user_is("user-U1")],
                "label": "1 filter",
            },
            "sample_size": 10,
        },
        format="json",
    )
    assert response.status_code == 200, response.content
    run = InsightRun.objects.get(id=response.json()["result"]["run_id"])
    sessions = {
        row[0]
        for row in ch_client.execute(
            "SELECT DISTINCT toString(trace_session_id) FROM spans "
            "WHERE toString(project_id) = %(project)s "
            "AND toString(end_user_id) = %(user)s",
            {"project": str(observe_project.id), "user": seeded["U1"]},
        )
    }
    assert len(sessions) == 3
    assert run.population_size == 3
    units = InsightUnit.objects.filter(run=run).values_list("unit_id", flat=True)
    assert set(units) == sessions
