"""The ClickHouse rows of a deleted project, on a real test server.

Each case runs the whole background work (``project_retirement.run_due``) and
skips when no test server is named, like the other live ClickHouse modules.
Most run twice: with merges stopped, so that every inserted row stays and only
the versions decide, and with the parts merged after each step, as the server
does on its own sooner or later.
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from django.utils import timezone

from conftest import (
    _ch_test_apply_v2_schema,
    _ch_test_http_port,
    _ch_test_native_client,
    _ch_test_owned_database,
    _open_ch_test_http_client,
)
from tracer.models.project import Project
from tracer.models.project_retirement import ProjectRetirement
from tracer.services import project_retirement
from tracer.services.clickhouse.v2 import project_tombstones, trace_writer
from tracer.services.clickhouse.v2.adapter import (
    CH_INSERT_COLUMNS,
    adapt,
    row_to_tuple,
)
from tracer.services.clickhouse.v2.query_service import reset_v2_query_client
from tracer.services.project_deletion import soft_delete_projects
from tracer.tests._ch_seed import _pg_row_from_django_span, seed_ch_trace_sessions
from tracer.tests.test_project_retirement import _deleted, _label, _score

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

TABLES = ("spans", "traces")
START = datetime(2026, 12, 28, 10, 5, tzinfo=UTC)
HOUR = timedelta(hours=1)
# The readers' idea of one span, and the table's.
READ_KEY = "project_id, observation_type, service_name, start_time, trace_id, id"
STORAGE_KEY = (
    "project_id, observation_type, service_name, toStartOfHour(start_time), "
    "trace_id, id"
)


@pytest.fixture(scope="module")
def ch_database():
    with _ch_test_owned_database("test_project_retirement_") as database:
        _ch_test_apply_v2_schema(database)
        client = _open_ch_test_http_client(database=database)
        try:
            for table in TABLES:
                client.command(f"SYSTEM STOP MERGES {table}")
            yield database, client
        finally:
            client.close()


@pytest.fixture
def clickhouse(ch_database, settings, monkeypatch):
    """Every reader and writer on the owned database, and a client of it."""
    database, client = ch_database
    with _ch_test_native_client(database=database) as native:
        connected = native.connection
        host, port = connected.host, connected.port
        user, password = connected.user, connected.password
    reset_v2_query_client()
    trace_writer._reset_client()
    settings.CLICKHOUSE = {**settings.CLICKHOUSE, "CH_ENABLED": True}
    settings.CLICKHOUSE_V2 = {
        "CH25_HOST": host,
        "CH25_TCP_PORT": port,
        "CH25_HTTP_PORT": _ch_test_http_port().port,
        "CH25_DATABASE": database,
        "CH25_USER": user,
        "CH25_PASSWORD": password,
        "CH25_SERVER_ENFORCED_READONLY": False,
    }
    monkeypatch.setattr(project_retirement, "_PAUSE_SECONDS", 0)
    try:
        yield client
    finally:
        reset_v2_query_client()
        trace_writer._reset_client()


@pytest.fixture(params=["apart", "merged"])
def settle(request, clickhouse):
    """Lets the server merge what was inserted so far, or keeps it apart."""
    merged = request.param == "merged"

    def merge():
        for table in TABLES if merged else ():
            clickhouse.command(f"SYSTEM START MERGES {table}")
            try:
                clickhouse.command(f"OPTIMIZE TABLE {table} FINAL")
            finally:
                # Not in between: then a case would not know what it reads.
                clickhouse.command(f"SYSTEM STOP MERGES {table}")

    settled: Any = merge
    settled.merged = merged
    return settled


@pytest.fixture
def other_project(organization, workspace):
    return Project.no_workspace_objects.create(
        name="Neighbour",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )


def _trace_id(*names):
    """A trace id of its own for these names, a UUID as the table wants it."""
    return str(uuid.uuid5(uuid.NAMESPACE_OID, "/".join(map(str, names))))


def _insert_trace(client, project, trace_id, *, version, session_id=None):
    now = datetime.now(UTC)
    row = trace_writer._trace_to_row(
        SimpleNamespace(
            id=trace_id,
            project_id=project.pk,
            project_version_id=None,
            name="trace",
            session_id=session_id,
            external_id=None,
            tags=[],
            metadata={},
            input=None,
            output=None,
            error=None,
            error_analysis_status=None,
            created_at=START,
            updated_at=now,
            deleted=False,
        ),
        version_ns=version,
    )
    client.insert("traces", [row], column_names=list(trace_writer._TRACE_COLUMNS))


def _span_row(project, span_id, *, version, start=START, **fields):
    organization_id = fields.get("organization_id", project.organization_id)
    row = _pg_row_from_django_span(
        SimpleNamespace(
            id=span_id,
            project_id=project.pk,
            project=SimpleNamespace(organization_id=organization_id),
            trace_id=fields.get("trace_id", _trace_id(project.pk, span_id)),
            observation_type="llm",
            resource_attributes={"service.name": fields.get("service", "svc")},
            parent_span_id=None,
            name="span",
            deleted=False,
            start_time=start,
            created_at=start,
            updated_at=start,
            end_time=start + timedelta(seconds=1),
        )
    )
    return (*row_to_tuple(adapt(row)), version)


def _insert_spans(client, rows):
    client.insert(
        "spans",
        rows,
        column_names=[*CH_INSERT_COLUMNS, "_version"],
        # As the tombstones are sent: rows of one storage key all stay.
        settings=dict(trace_writer.NO_INSERT_DEDUP),
    )


def _insert_span(client, project, span_id, **fields):
    _insert_spans(client, [_span_row(project, span_id, **fields)])


def _before():
    return time.time_ns() - 3_600_000_000_000


def _after():
    return time.time_ns() + 3_600_000_000_000


def _live_spans(client, project, *, key=STORAGE_KEY):
    """The ids whose newest row is live; one for each ``key`` that has one."""
    rows = client.query(
        f"SELECT id FROM spans WHERE project_id = toUUID('{project.pk}') "
        f"GROUP BY {key} HAVING argMax(is_deleted, _version) = 0 ORDER BY id"
    ).result_rows
    return [row[0] for row in rows]


def _live_traces(client, project):
    rows = client.query(
        f"SELECT toString(id) FROM traces WHERE project_id = toUUID('{project.pk}') "
        "GROUP BY project_id, id HAVING argMax(is_deleted, _version) = 0"
    ).result_rows
    return {row[0] for row in rows}


def _delete(project):
    with patch("tracer.services.project_deletion.publish_project_invalidation"):
        soft_delete_projects(
            Project.no_workspace_objects.filter(pk=project.pk), "observe"
        )


def _run(project):
    ProjectRetirement.objects.filter(pk=project.pk).update(due_at=timezone.now())
    counts = project_retirement.run_due(300)
    assert counts["failed"] == 0
    return counts


def _job(project):
    return ProjectRetirement.objects.get(pk=project.pk)


def test_the_rows_of_one_project_are_marked_up_to_the_deletion(
    clickhouse, settle, observe_project, other_project, monkeypatch
):
    monkeypatch.setattr(project_tombstones, "PAGE_ROWS", 2)
    monkeypatch.setattr(project_tombstones, "KEY_ROWS", 3)
    traces = [str(uuid.uuid4()) for _ in range(5)]
    for trace_id in traces:
        _insert_trace(clickhouse, observe_project, trace_id, version=_before())
    later_trace, other_trace = str(uuid.uuid4()), str(uuid.uuid4())
    _insert_trace(clickhouse, observe_project, later_trace, version=_after())
    _insert_trace(clickhouse, other_project, other_trace, version=_before())
    next_day = START + timedelta(days=1)
    for span_id, start in (
        ("a", START),
        ("b", START),
        ("c", START + 3 * HOUR),
        ("d", START + 13 * HOUR),
        ("e", next_day),
    ):
        _insert_span(
            clickhouse, observe_project, span_id, start=start, version=_before()
        )
    # The sender named no organization. The project tells.
    _insert_span(
        clickhouse, observe_project, "f", version=_before(), organization_id=None
    )
    _insert_span(clickhouse, observe_project, "sent-later", version=_after())
    _insert_span(clickhouse, other_project, "neighbour", version=_before())

    _delete(observe_project)
    counts = _run(observe_project)
    settle()

    assert counts["rows"] == 5 + 6
    for _ in range(2):
        assert _live_traces(clickhouse, observe_project) == {later_trace}
        assert _live_traces(clickhouse, other_project) == {other_trace}
        assert _live_spans(clickhouse, observe_project) == ["sent-later"]
        assert _live_spans(clickhouse, other_project) == ["neighbour"]
        # Again: nothing is left, and nothing changes.
        assert _run(observe_project)["rows"] == 0
        settle()
    assert _job(observe_project).unresolved == []


def test_a_replacement_in_the_same_hour_decides_for_the_older_row(
    clickhouse, settle, observe_project
):
    moved = START + timedelta(minutes=10)
    # Moved before the deletion: both starts go.
    first = _before()
    _insert_span(clickhouse, observe_project, "moved", version=first)
    _insert_span(clickhouse, observe_project, "moved", version=first + 1, start=moved)
    # Moved after it: the key belongs to the newer row.
    _insert_span(clickhouse, observe_project, "replaced", version=first)
    _insert_span(clickhouse, observe_project, "replaced", version=_after(), start=moved)

    _delete(observe_project)
    _run(observe_project)
    settle()

    assert _live_spans(clickhouse, observe_project) == ["replaced"]
    # No reader still sees the first start of the span that moved.
    assert "moved" not in _live_spans(clickhouse, observe_project, key=READ_KEY)
    # Without tombstones in the way, a merge keeps the newer row.
    kept = clickhouse.query(
        "SELECT start_time FROM spans FINAL WHERE id = 'replaced' "
        f"AND project_id = toUUID('{observe_project.pk}')"
    ).result_rows
    assert [row[0].minute for row in kept] == [moved.minute]


def test_a_key_shared_with_another_organization_is_left_alone(
    clickhouse, settle, observe_project
):
    stranger = uuid.uuid4()
    older = _before()
    for span_id, ours, theirs in (("their-newer", 0, 1), ("our-newer", 1, 0)):
        _insert_span(clickhouse, observe_project, span_id, version=older + ours)
        _insert_span(
            clickhouse,
            observe_project,
            span_id,
            version=older + theirs,
            start=START + timedelta(minutes=1),
            organization_id=stranger,
        )
    _insert_span(clickhouse, observe_project, "ours", version=older)

    _delete(observe_project)
    counts = _run(observe_project)
    settle()

    assert counts["rows"] == 1
    assert _live_spans(clickhouse, observe_project) == ["our-newer", "their-newer"]
    assert _job(observe_project).unresolved == ["clickhouse_spans"]
    assert _job(observe_project).finished_at is None


def test_spans_that_differ_in_the_service_only_are_judged_apart(
    clickhouse, settle, observe_project
):
    older = _before()
    same = {"version": older, "trace_id": _trace_id("shared")}
    for service in ("checkout", "search"):
        _insert_span(clickhouse, observe_project, "same", service=service, **same)
    # Another organization replaced one of the two before the deletion.
    _insert_span(
        clickhouse,
        observe_project,
        "same",
        service="search",
        version=older + 1,
        trace_id=same["trace_id"],
        start=START + timedelta(minutes=1),
        organization_id=uuid.uuid4(),
    )

    _delete(observe_project)
    counts = _run(observe_project)
    settle()

    assert counts["rows"] == 1
    live = clickhouse.query(
        "SELECT service_name, argMax(start_time, _version) FROM spans "
        f"WHERE project_id = toUUID('{observe_project.pk}') "
        f"GROUP BY {STORAGE_KEY} HAVING argMax(is_deleted, _version) = 0"
    ).result_rows
    assert [(service, start.minute) for service, start in live] == [
        ("search", START.minute + 1)
    ]
    assert _job(observe_project).unresolved == ["clickhouse_spans"]


def test_a_key_another_organization_got_after_the_listing_is_left_alone(
    clickhouse, settle, observe_project, monkeypatch
):
    older = _before()
    _insert_span(clickhouse, observe_project, "taken", version=older)
    _insert_span(clickhouse, observe_project, "ours", version=older)
    listing = project_tombstones.live_span_keys

    def list_then_store(*args, **kwargs):
        found = listing(*args, **kwargs)
        if "taken" in {span.key[-1] for span in found.spans}:
            _insert_span(
                clickhouse,
                observe_project,
                "taken",
                version=older + 1,
                start=START + timedelta(minutes=1),
                organization_id=uuid.uuid4(),
            )
        return found

    monkeypatch.setattr(project_tombstones, "live_span_keys", list_then_store)

    _delete(observe_project)
    counts = _run(observe_project)
    settle()

    assert counts["rows"] == 1
    assert _live_spans(clickhouse, observe_project) == ["taken"]
    assert _job(observe_project).unresolved == ["clickhouse_spans"]


@pytest.mark.parametrize("written", ["before", "after"])
def test_a_row_written_while_the_tombstones_are_is_kept(
    clickhouse, settle, observe_project, monkeypatch, written
):
    trace_id = str(uuid.uuid4())
    _insert_trace(clickhouse, observe_project, trace_id, version=_before())
    _insert_span(clickhouse, observe_project, "sent-again", version=_before())
    _insert_span(clickhouse, observe_project, "gone", version=_before())
    write_spans = project_tombstones.write_spans
    write_traces = project_tombstones.write_traces

    def around(write, send_again):
        def write_around(rows):
            if written == "before":
                send_again()
            write(rows)
            settle()
            if written == "after":
                send_again()

        return write_around

    monkeypatch.setattr(
        project_tombstones,
        "write_spans",
        around(
            write_spans,
            lambda: _insert_span(
                clickhouse, observe_project, "sent-again", version=time.time_ns()
            ),
        ),
    )
    monkeypatch.setattr(
        project_tombstones,
        "write_traces",
        around(
            write_traces,
            lambda: _insert_trace(
                clickhouse, observe_project, trace_id, version=time.time_ns()
            ),
        ),
    )

    _delete(observe_project)
    _run(observe_project)
    settle()

    assert _live_spans(clickhouse, observe_project) == ["sent-again"]
    assert _live_traces(clickhouse, observe_project) == {trace_id}
    # The pass that checks the work keeps them too.
    assert _run(observe_project)["rows"] == 0
    assert _live_spans(clickhouse, observe_project) == ["sent-again"]


def test_a_row_that_was_on_its_way_is_found_by_the_next_pass(
    clickhouse, settle, observe_project
):
    sent = _before()
    _insert_span(clickhouse, observe_project, "stored", version=sent)
    _delete(observe_project)
    assert _run(observe_project)["rows"] == 1
    assert _job(observe_project).finished_at is None

    # Converted before the deletion, inserted after the first pass.
    _insert_span(clickhouse, observe_project, "stored", version=sent + 1)
    _insert_span(clickhouse, observe_project, "late", version=sent)
    settle()
    # The tombstone that is there already covers the first one.
    assert _live_spans(clickhouse, observe_project) == ["late"]

    assert _run(observe_project)["rows"] == 1
    settle()
    assert _live_spans(clickhouse, observe_project) == []


def test_many_starts_of_one_span_are_written_a_page_at_a_time(
    clickhouse, settle, observe_project, monkeypatch
):
    monkeypatch.setattr(project_tombstones, "PAGE_ROWS", 2)
    sent = _before()
    for minute in range(5):
        _insert_span(
            clickhouse,
            observe_project,
            "many",
            version=sent + minute,
            start=START + timedelta(minutes=minute),
        )
    _insert_span(clickhouse, observe_project, "one", version=sent)
    sizes = []
    write = project_tombstones.write_spans

    def count_and_write(rows):
        sizes.append(len(rows))
        write(rows)

    monkeypatch.setattr(project_tombstones, "write_spans", count_and_write)

    _delete(observe_project)
    settle()
    _run(observe_project)

    assert max(sizes) <= 2
    # Merged first, the five starts are one row.
    assert sum(sizes) == (2 if settle.merged else 6)
    assert _live_spans(clickhouse, observe_project, key=READ_KEY) == []


def test_a_lost_worker_leaves_no_start_of_a_large_key_behind(
    clickhouse, observe_project, monkeypatch
):
    # Merges stay stopped: every start is a row of its own to the end. More are
    # left behind the first page than one read lists.
    count = project_tombstones._KEY_STARTS + project_tombstones.PAGE_ROWS + 205
    sent = _before()
    _insert_spans(
        clickhouse,
        [
            _span_row(
                observe_project,
                "many",
                version=sent + number,
                start=START + timedelta(milliseconds=number),
            )
            for number in range(count)
        ],
    )
    write = project_tombstones.write_spans

    def write_and_stop(rows):
        write(rows)
        raise SystemExit

    monkeypatch.setattr(project_tombstones, "write_spans", write_and_stop)
    _delete(observe_project)
    with pytest.raises(SystemExit):
        _run(observe_project)
    # The page is in ClickHouse, and nobody noted that it is.
    left = count - project_tombstones.PAGE_ROWS
    assert len(_live_spans(clickhouse, observe_project, key=READ_KEY)) == left

    monkeypatch.setattr(project_tombstones, "write_spans", write)
    assert _run(observe_project)["rows"] == left
    assert _live_spans(clickhouse, observe_project, key=READ_KEY) == []
    assert _run(observe_project)["rows"] == 0


def test_the_projects_that_ever_had_an_id_are_named(
    clickhouse, observe_project, other_project
):
    session_id = str(uuid.uuid4())
    shared_trace = str(uuid.uuid4())
    _insert_span(clickhouse, observe_project, "shared", version=_before())
    _insert_span(clickhouse, other_project, "shared", version=_before())
    _insert_span(
        clickhouse,
        other_project,
        "disputed",
        version=_before(),
        organization_id=uuid.uuid4(),
    )
    # Neither this trace nor this session has a span.
    _insert_trace(
        clickhouse,
        observe_project,
        shared_trace,
        version=_before(),
        session_id=session_id,
    )
    seed_ch_trace_sessions(
        [SimpleNamespace(id=session_id, project_id=other_project.pk, name="s")],
        client=clickhouse,
    )
    _delete(observe_project)
    _run(observe_project)
    ours, theirs = str(observe_project.pk), str(other_project.pk)

    def owners(kind, source_id, projects=(ours, theirs)):
        """What each table that is asked about this kind answers."""
        return {
            read.table: project_tombstones.projects_of_sources(
                projects, observe_project.organization_id, read, [source_id]
            )
            for read in project_tombstones.SOURCE_READS
            if read.kind == kind
        }

    # A deleted row still tells whose its id was.
    assert owners("span", "shared") == {
        "spans": {("shared", ours, False), ("shared", theirs, False)}
    }
    assert owners("span", "shared", [theirs]) == {"spans": {("shared", theirs, False)}}
    assert owners("span", "disputed") == {"spans": {("disputed", theirs, True)}}
    of_span = _trace_id(observe_project.pk, "shared")
    assert owners("trace", of_span) == {
        "spans": {(of_span, ours, False)},
        "traces": set(),
    }
    assert owners("trace", shared_trace) == {
        "spans": set(),
        "traces": {(shared_trace, ours, False)},
    }
    assert owners("session", session_id) == {
        "spans": set(),
        "traces": {(session_id, ours, False)},
        "trace_sessions": {(session_id, theirs, False)},
    }


@pytest.mark.parametrize("sibling", [False, True])
def test_a_score_on_a_trace_without_spans_goes_with_its_only_owner(
    clickhouse, observe_project, other_project, user, sibling
):
    trace_id = str(uuid.uuid4())
    _insert_trace(clickhouse, observe_project, trace_id, version=_before())
    if sibling:
        _insert_trace(clickhouse, other_project, trace_id, version=_before())
    score = _score(
        observe_project,
        user,
        _label(observe_project, names_project=False),
        trace_id,
        names_project=False,
    )
    score.save()

    _delete(observe_project)
    _run(observe_project)

    assert _deleted(score) is not sibling
    assert _job(observe_project).unresolved == (["unstamped_scores"] if sibling else [])
