"""Deleting traces that exist only in ClickHouse, and what was read from them.

A collector writes spans to ClickHouse and no Postgres row, so what Topics and
Ask read from a session is found through the session ids on its spans. Every
delete runs through its real route and the real test ClickHouse.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone
from rest_framework import status

from tracer.models.eval_task import EvalTask, EvalTaskStatus
from tracer.models.topics import (
    Topic,
    TopicAssignment,
    TopicMapPoint,
    TopicReviewItem,
    TopicSessionFact,
)
from tracer.models.trace import Trace
from tracer.models.trace_session import TraceSession
from tracer.services import analysis_retention, trace_delete
from tracer.services.clickhouse.query_builders.base import NIL_UUID
from tracer.services.clickhouse.v2 import collector_tombstones
from tracer.services.topics import store, sweep, transcript
from tracer.tasks import trace_delete_cascade
from tracer.tests._ch_seed import seed_ch_spans
from tracer.tests._topics import live, switch_on
from tracer.tests.test_analysis_retention import instant
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_observe_api_gaps import _api_key_client, _mint_api_key

pytestmark = [pytest.mark.django_db, pytest.mark.integration]


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch, "insights", "turing_models")
    monkeypatch.setattr("tfc.ee_gates.forget_analysis_evidence", lambda run_id: None)
    monkeypatch.setattr(
        "tracer.services.project_deletion._pause_eval_task_workflows", lambda ids: None
    )
    return settings


def _trace(project, session_id, *, minutes_ago=30) -> str:
    """One collector trace of the session: a root span in ClickHouse only."""
    at = timezone.now() - timedelta(minutes=minutes_ago)
    trace_id = str(uuid.uuid4())
    seed_ch_spans(
        [
            SimpleNamespace(
                id=uuid.uuid4().hex[:16],
                trace_id=trace_id,
                project_id=project.id,
                project=project,
                trace_session_id=session_id,
                parent_span_id=None,
                name="chat",
                observation_type="agent",
                start_time=at,
                end_time=at + timedelta(seconds=1),
                created_at=at,
                updated_at=at,
                input="Where is my money?",
                output="On its way.",
            )
        ]
    )
    return trace_id


def _read(project, session_id, words="Where is my money?") -> SimpleNamespace:
    """Everything Topics and Ask keep of one session they have read."""
    fact = store.upsert_fact(
        project,
        "sessions",
        session_id,
        summary=words,
        lens_readings={"want": {"answer": words, "label": ""}},
        quotes=[{"quote": words, "turn": 1}],
    )
    store.assign(
        project, "want", fact, None, assigned_by="centroid", taxonomy_version=1
    )
    TopicMapPoint.objects.create(
        project=project, lens="want", fact=fact, unit_id=session_id
    )
    item = TopicReviewItem.objects.create(
        project=project,
        lens="want",
        proposed_name="Late refunds",
        quotes=[{"quote": words, "session_id": session_id}],
    )
    cause = Topic.objects.create(
        project=project,
        lens="want",
        name="Refunds",
        root_cause={
            "text": "Refunds are late",
            "evidence": [{"quote": words, "unit_id": session_id}],
        },
    )
    asked = []
    for unit, row_id in (("sessions", session_id), ("users", str(uuid.uuid4()))):
        task, _, row = instant(project, timezone.now(), unit=unit, row_id=row_id)
        # A run that has finished, and that knows which sessions it read.
        EvalTask.objects.filter(pk=task.pk).update(status=EvalTaskStatus.COMPLETED)
        row.source_session_ids = [session_id]
        row.save(update_fields=["source_session_ids"])
        asked.append(task)
    return SimpleNamespace(fact=fact, item=item, cause=cause, asked=asked)


def _assert_gone(read) -> None:
    fact = TopicSessionFact._base_manager.get(pk=read.fact.pk)
    assert fact.deleted
    assert (fact.summary, fact.lens_readings, fact.quotes) == ("", {}, [])
    for model in (TopicAssignment, TopicMapPoint):
        rows = model._base_manager.filter(fact_id=read.fact.pk)
        assert set(rows.values_list("deleted", flat=True)) == {True}
    read.item.refresh_from_db()
    read.cause.refresh_from_db()
    assert read.item.quotes == []
    assert read.cause.root_cause["evidence"] == []
    for task in read.asked:
        assert EvalTask._base_manager.get(pk=task.pk).deleted


def _assert_kept(read) -> None:
    assert not TopicSessionFact._base_manager.get(pk=read.fact.pk).deleted
    for model in (TopicAssignment, TopicMapPoint):
        assert not model._base_manager.get(fact_id=read.fact.pk).deleted
    read.item.refresh_from_db()
    assert len(read.item.quotes) == 1
    for task in read.asked:
        assert not EvalTask._base_manager.get(pk=task.pk).deleted


@pytest.fixture
def key_client(organization, user, workspace):
    return _api_key_client(
        *_mint_api_key(organization, user, scope="full", workspace=workspace)
    )


@pytest.fixture
def delete(auth_client, key_client, observe_project):
    """Delete the session's traces the way each surface does."""
    public = f"/tracer/public/v1/projects/{observe_project.id}"

    def run(route, session_id, trace_ids):
        if route == "public-thread":
            client, path = key_client, f"{public}/threads/{session_id}/delete/"
            body = {"confirm": True}
        elif route == "public-traces":
            client, path = key_client, f"{public}/traces/delete/"
            body = {"trace_ids": trace_ids}
        else:
            client, path = auth_client, f"/tracer/project/{observe_project.id}"
            path += "/traces/delete/"
            body = {"trace_ids": trace_ids, "confirm_count": len(trace_ids)}
        response = client.post(path, body, format="json")
        assert response.status_code == status.HTTP_200_OK, response.content

    return run


@pytest.mark.parametrize("route", ["public-thread", "public-traces", "observe"])
def test_deleting_a_whole_session_takes_everything_read_from_it(
    observe_project, delete, route
):
    session_id, other_id = str(uuid.uuid4()), str(uuid.uuid4())
    trace_ids = [_trace(observe_project, session_id) for _ in range(2)]
    other_trace = _trace(observe_project, other_id)
    read, other = _read(observe_project, session_id), _read(observe_project, other_id)

    delete(route, session_id, trace_ids)

    live_now = collector_tombstones.live_span_counts(
        observe_project.id, [*trace_ids, other_trace]
    )
    assert live_now == {other_trace: 1}
    _assert_gone(read)
    _assert_kept(other)


def test_deleting_one_trace_of_a_live_session_takes_the_sessions_whole_reading(
    observe_project, delete
):
    """The reading may quote the deleted trace, so it goes whole, as when the
    trace has a Postgres row. The sweep takes the session as never read, so
    its next activity has it read again from what is left."""
    session_id = str(uuid.uuid4())
    config = live(observe_project, last_swept_at=timezone.now() - timedelta(minutes=20))
    gone = _trace(observe_project, session_id, minutes_ago=50)
    left = _trace(observe_project, session_id, minutes_ago=40)
    read = _read(observe_project, session_id)

    delete("public-traces", session_id, [gone])

    counts = collector_tombstones.live_span_counts(observe_project.id, [gone, left])
    assert counts == {left: 1}
    _assert_gone(read)
    assert sweep.scan(config, timezone.now())[0] == []
    _trace(observe_project, session_id, minutes_ago=12)
    assert sweep.scan(config, timezone.now())[0] == [session_id]


@pytest.mark.parametrize("stored", ["clickhouse", "postgres"])
def test_where_each_trace_is_read_a_delete_takes_its_sessions_readings(
    observe_project, delete, stored
):
    """A project read trace by trace. Wherever the traces are stored, deleting
    one takes the readings of its session's traces, and of no other's."""
    sessions = [TraceSession.objects.create(project=observe_project) for _ in "ab"]
    placed = [sessions[0], sessions[0], sessions[1]]
    if stored == "clickhouse":
        traces = [_trace(observe_project, str(session.id)) for session in placed]
    else:
        rows = [
            Trace.objects.create(project=observe_project, name="call", session=session)
            for session in placed
        ]
        traces = [str(row.id) for row in rows]
    facts = [
        store.upsert_fact(
            observe_project, "traces", trace_id, attrs={"session_id": str(session.id)}
        )
        for trace_id, session in zip(traces, placed, strict=True)
    ]

    delete("public-traces", str(sessions[0].id), [traces[0]])

    kept = [TopicSessionFact._base_manager.get(pk=fact.pk).deleted for fact in facts]
    assert kept == [True, True, False]


def test_a_cascade_that_failed_serves_nothing_and_its_retry_finishes(
    observe_project,
    auth_client,
    user,
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    """The spans are gone and the reading is still stored until the queued
    retry runs. The retry is given the traces only and finds the session."""
    live(observe_project)
    session_id = str(uuid.uuid4())
    trace_id = _trace(observe_project, session_id)
    read = _read(observe_project, session_id, words="Private words")
    retry = trace_delete_cascade.retire_ch_only_dependents_task
    queued = []
    monkeypatch.setattr(
        retry, "delay", lambda *args, **kwargs: queued.append((args, kwargs))
    )

    def unavailable(**kwargs):
        raise ConnectionError("database down")

    with monkeypatch.context() as failing:
        failing.setattr(analysis_retention, "retire_analysis_sources", unavailable)
        with django_capture_on_commit_callbacks(execute=True):
            deleted, failed = trace_delete.delete_traces(
                observe_project,
                [trace_id],
                actor=user,
                source=trace_delete.SOURCE_OBSERVE_UI,
            )
    assert (deleted, failed) == ([trace_id], [])
    _assert_kept(read)

    response = auth_client.get(
        "/tracer/topics/transcript/",
        {
            "project_id": str(observe_project.id),
            "unit_id": session_id,
            "lens": "want",
        },
    )
    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    assert "Private words" not in response.content.decode()

    ((args, kwargs),) = queued
    retry._original_func(*args, **kwargs)
    _assert_gone(read)


def test_a_unit_was_deleted_only_when_all_its_spans_are_tombstones(observe_project):
    session_id, moved_to = str(uuid.uuid4()), str(uuid.uuid4())
    first, second = (_trace(observe_project, session_id) for _ in range(2))
    project_id = observe_project.id

    def deleted(unit, unit_id):
        return transcript.was_deleted(project_id, unit, unit_id)

    # Never stored, or dropped with its rows by retention: no tombstone.
    assert deleted("sessions", moved_to) is False
    assert deleted("traces", str(uuid.uuid4())) is False
    assert deleted("sessions", session_id) is deleted("traces", first) is False

    collector_tombstones.tombstone_spans(project_id, [first], limit=10)
    assert deleted("traces", first) is True
    assert deleted("sessions", session_id) is False

    collector_tombstones.tombstone_spans(project_id, [second], limit=10)
    assert deleted("sessions", session_id) is True
    # The same spans of another project are not this project's.
    assert transcript.was_deleted(uuid.uuid4(), "sessions", session_id) is False


def test_a_traces_sessions_are_found_before_and_after_its_delete(observe_project):
    session_id = str(uuid.uuid4())
    # A trace of no session, written either way, names none.
    trace_ids = [
        _trace(observe_project, session) for session in (session_id, None, NIL_UUID)
    ]

    def sessions():
        return collector_tombstones.session_ids_of_traces(observe_project.id, trace_ids)

    assert sessions() == [session_id]
    collector_tombstones.tombstone_spans(observe_project.id, trace_ids, limit=10)
    assert sessions() == [session_id]
    assert collector_tombstones.session_ids_of_traces(uuid.uuid4(), trace_ids) == []
    assert collector_tombstones.session_ids_of_traces(observe_project.id, []) == []
