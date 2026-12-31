"""Deleting traces that exist only in ClickHouse, and what was read from them.

A collector writes spans to ClickHouse and no Postgres row, so what Topics and
Ask read from a session is found through the session ids on its spans. Every
delete runs through its real route and the real test ClickHouse.
"""

from __future__ import annotations

import re
import uuid
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status

from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import Score
from tfc.temporal.common.registry import TEMPORAL_ACTIVITY_MODULES
from tfc.temporal.drop_in.workflow import TaskRunnerInput, _resolve_retry_policy
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RunType
from tracer.models.insights import InsightRun
from tracer.models.instant_eval import InstantEvalRow
from tracer.models.observation_span import EvalLogger, EvalTargetType
from tracer.models.observe_comment import ObserveComment
from tracer.models.project import Project
from tracer.models.topics import (
    Topic,
    TopicAssignment,
    TopicMapPoint,
    TopicReadingVerdict,
    TopicReviewItem,
    TopicSessionFact,
)
from tracer.models.trace import Trace
from tracer.models.trace_annotation import TraceAnnotation
from tracer.models.trace_session import TraceSession
from tracer.services import analysis_retention, trace_delete
from tracer.services.clickhouse.query_builders.base import NIL_UUID
from tracer.services.clickhouse.v2 import collector_tombstones
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
from tracer.services.eval_tasks import entries
from tracer.services.topics import store, sweep, transcript
from tracer.tasks import span_tombstones, trace_delete_cascade
from tracer.tests import test_topics_topic_page_2_sessions as listed
from tracer.tests._ch_seed import (
    seed_ch_spans,
    seed_ch_trace_sessions,
    seed_ch_traces,
)
from tracer.tests._topics import elsewhere, live, switch_on, topic
from tracer.tests.test_analysis_retention import instant, report
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_observe_api_gaps import _api_key_client, _mint_api_key
from tracer.views import public_query

pytestmark = [pytest.mark.django_db, pytest.mark.integration]


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch, "insights", "turing_models")
    monkeypatch.setattr("tfc.ee_gates.forget_analysis_evidence", lambda run_id: None)
    monkeypatch.setattr(
        "tracer.services.project_deletion._pause_eval_task_workflows", lambda ids: None
    )
    return settings


def _trace(project, session_id, *, minutes_ago=30, **fields) -> str:
    """One collector trace of the session: a root span in ClickHouse only,
    with these ``fields``."""
    at = timezone.now() - timedelta(minutes=minutes_ago)
    span = {
        "id": uuid.uuid4().hex[:16],
        "trace_id": str(uuid.uuid4()),
        "project_id": project.id,
        "project": project,
        "trace_session_id": session_id,
        "parent_span_id": None,
        "name": "chat",
        "observation_type": "agent",
        "start_time": at,
        "end_time": at + timedelta(seconds=1),
        "created_at": at,
        "updated_at": at,
        "input": "Where is my money?",
        "output": "On its way.",
        **fields,
    }
    seed_ch_spans([SimpleNamespace(**span)])
    return str(span["trace_id"])


def _asked(project, unit, row_id, session_id) -> EvalTask:
    """An Ask run that has finished, and that knows which session it read."""
    task, _, row = instant(project, timezone.now(), unit=unit, row_id=row_id)
    EvalTask.objects.filter(pk=task.pk).update(status=EvalTaskStatus.COMPLETED)
    row.source_session_ids = [session_id]
    row.save(update_fields=["source_session_ids"])
    return task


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
    TopicReadingVerdict.objects.create(
        project=project, lens="want", fact=fact, verdict="right", read_at=fact.read_at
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
    asked = [
        _asked(project, unit, row_id, session_id)
        for unit, row_id in (("sessions", session_id), ("users", str(uuid.uuid4())))
    ]
    return SimpleNamespace(fact=fact, item=item, cause=cause, asked=asked)


def _assert_gone(read) -> None:
    fact = TopicSessionFact._base_manager.get(pk=read.fact.pk)
    assert fact.deleted
    assert (fact.summary, fact.lens_readings, fact.quotes) == ("", {}, [])
    for model in (TopicAssignment, TopicMapPoint):
        rows = model._base_manager.filter(fact_id=read.fact.pk)
        assert set(rows.values_list("deleted", flat=True)) == {True}
    assert not TopicReadingVerdict.objects.filter(fact_id=read.fact.pk).exists()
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
    assert TopicReadingVerdict.objects.filter(fact_id=read.fact.pk).exists()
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


def _stored(project, session, where) -> str:
    """One more trace of the session, as a collector or the SDK stores it."""
    if where == "clickhouse":
        return _trace(project, str(session.id))
    row = Trace.objects.create(project=project, name="call", session=session)
    return str(row.id)


def _read_by_trace(project, trace_id, session_id) -> list:
    """What is kept of one trace read on its own: Topics' reading, an Ask run
    over traces and one over spans, and a report over traces. Each records
    the session the trace was in."""
    fact = store.upsert_fact(
        project, "traces", trace_id, attrs={"session_id": session_id}
    )
    span = _asked(project, "spans", uuid.uuid4().hex[:16], session_id)
    span.instant_rows.update(trace_id=trace_id)
    _, run, unit = report(project, timezone.now(), unit="traces")
    unit.unit_id = trace_id
    unit.session_id = session_id
    unit.metrics = {
        "source_trace_ids": [trace_id],
        "source_session_ids": [session_id],
    }
    unit.save(update_fields=["unit_id", "session_id", "metrics"])
    return [fact, _asked(project, "traces", trace_id, session_id), span, run]


def _gone(rows) -> set:
    return {type(row)._base_manager.get(pk=row.pk).deleted for row in rows}


@pytest.mark.parametrize("where", ["clickhouse", "postgres"])
def test_a_deleted_trace_leaves_what_was_read_of_its_sessions_other_traces(
    observe_project, delete, where
):
    """Wherever the traces are stored, deleting one takes what was read of it
    and of its session as a whole, and nothing read of the session's other
    trace, which is still there and would not be read again."""
    session, other = (
        TraceSession.objects.create(project=observe_project) for _ in "ab"
    )
    traces = [_stored(observe_project, of, where) for of in (session, session, other)]
    gone, sibling, elsewhere = (
        _read_by_trace(observe_project, trace_id, str(of.id))
        for trace_id, of in zip(traces, (session, session, other), strict=True)
    )
    whole = _read(observe_project, str(session.id))
    reported = _reported(observe_project, str(session.id))
    _, by_user, unit = report(observe_project, timezone.now(), unit="users")
    unit.metrics = {"source_trace_ids": [], "source_session_ids": [str(session.id)]}
    unit.save(update_fields=["metrics"])

    delete("public-traces", str(session.id), traces[:1])

    assert _gone(gone) == {True}
    assert _gone(sibling) == _gone(elsewhere) == {False}
    _assert_gone(whole)
    assert _gone([reported, by_user]) == {True}


@pytest.mark.parametrize("route", ["public-thread", "session"])
def test_a_session_deleted_whole_takes_what_was_read_of_every_trace(
    observe_project, delete, auth_client, route
):
    session, other = (
        TraceSession.objects.create(project=observe_project) for _ in "ab"
    )
    read = [
        _read_by_trace(observe_project, _trace(observe_project, str(of.id)), str(of.id))
        for of in (session, session, other)
    ]
    if route == "session":
        # Its traces have no Postgres row: they are found by their session.
        response = auth_client.delete(f"/tracer/trace-session/{session.id}/")
        assert response.status_code == status.HTTP_204_NO_CONTENT, response.content
    else:
        delete(route, str(session.id), [])

    assert [_gone(rows) for rows in read] == [{True}, {True}, {False}]


@pytest.mark.parametrize("together", [True, False], ids=["one-delete", "one-by-one"])
def test_the_results_of_an_ask_run_go_with_each_trace_it_read(
    observe_project, custom_eval_config, delete, together
):
    """The trace with a Postgres row goes first and ends the run, whose eval
    task is deleted by the time the collector's trace goes: what the run found
    there goes all the same."""
    session = TraceSession.objects.create(project=observe_project)
    traces = [
        _stored(observe_project, session, where) for where in ("postgres", "clickhouse")
    ]
    task = _asked(observe_project, "traces", traces[0], str(session.id))
    task.instant_rows.create(row_id=traces[1], unit="traces")
    results = [
        EvalLogger.objects.create(
            trace_id=trace_id,
            observation_span_id=uuid.uuid4().hex[:16],
            custom_eval_config=custom_eval_config,
            target_type=EvalTargetType.TRACE,
            output_float=0.2,
            eval_task_id=str(task.id),
        )
        for trace_id in traces
    ]

    for deleted in [traces] if together else [traces[:1], traces[1:]]:
        delete("public-traces", str(session.id), deleted)

    assert _gone([task, *results]) == {True}


@pytest.mark.parametrize("where", ["clickhouse", "postgres"])
def test_a_deleted_trace_keeps_older_ask_runs_that_name_other_units(
    observe_project, delete, where
):
    """The oldest Ask rows do not record their sessions, but each names the
    trace or session it read: those two go, wherever the trace is stored."""
    session = TraceSession.objects.create(project=observe_project)
    trace_id = _stored(observe_project, session, where)

    def asked(unit, row_id):
        task = _asked(observe_project, unit, row_id, None)
        task.instant_rows.update(source_session_ids=None)
        return task

    named = [asked("traces", trace_id), asked("sessions", str(session.id))]
    others = [asked(unit, str(uuid.uuid4())) for unit in ("traces", "sessions")]

    delete("public-traces", str(session.id), [trace_id])

    assert _gone(named) == {True}
    assert _gone(others) == {False}


@pytest.mark.parametrize("way", ["one-request", "two-requests", "chunks"])
def test_a_run_that_has_ended_leaves_no_result_on_a_trace_deleted_after_it(
    observe_project, custom_eval_config, delete, monkeypatch, way
):
    """One finished Ask run read two traces. The first one deleted ends it;
    its result on the other goes with that trace, whether they are deleted
    in one request, one of them stored in Postgres, or in two, or as a
    session of more traces than one chunk takes."""
    session = TraceSession.objects.create(project=observe_project)
    first = "postgres" if way == "one-request" else "clickhouse"
    trace_ids = [
        _stored(observe_project, session, where) for where in (first, "clickhouse")
    ]
    task = _asked(observe_project, "traces", trace_ids[0], str(session.id))
    InstantEvalRow.objects.create(
        task=task, row_id=trace_ids[1], unit="traces", time=timezone.now()
    )
    results = [
        EvalLogger.objects.create(
            trace_id=trace_id,
            observation_span_id=uuid.uuid4().hex[:16],
            custom_eval_config=custom_eval_config,
            target_type=EvalTargetType.TRACE,
            output_float=0.2,
            eval_task_id=str(task.id),
        )
        for trace_id in trace_ids
    ]

    if way == "chunks":
        monkeypatch.setattr("tracer.views.public_query.CHUNK", 1)
        delete("public-thread", str(session.id), trace_ids)
    elif way == "two-requests":
        delete("public-traces", str(session.id), trace_ids[:1])
        assert _gone([task, results[0]]) == {True}
        assert _gone(results[1:]) == {False}
        delete("public-traces", str(session.id), trace_ids[1:])
    else:
        delete("public-traces", str(session.id), trace_ids)

    assert _gone([task, *results]) == {True}


WAITS_FOR_CLICKHOUSE = (
    trace_delete_cascade.retire_ch_only_session_copies_task,
    trace_delete_cascade.retire_merged_session_copies_task,
    trace_delete_cascade.retire_thread_results_task,
    trace_delete_cascade.retire_session_results_task,
)
RETRIES = (trace_delete_cascade.retire_ch_only_dependents_task, *WAITS_FOR_CLICKHOUSE)


@contextmanager
def _down(monkeypatch, module, step):
    def unavailable(*args, **kwargs):
        raise ConnectionError("down")

    with monkeypatch.context() as failing:
        failing.setattr(module, step, unavailable)
        yield


@pytest.fixture
def queued(monkeypatch, django_capture_on_commit_callbacks):
    """The retries queued so far, each a call that runs it once as the worker
    does and is named after its task."""
    retries = []

    def queue(task):
        def delay(*args, **kwargs):
            def attempt():
                with django_capture_on_commit_callbacks(execute=True):
                    task._original_func(*args, **kwargs)

            attempt.__name__ = task.__name__
            retries.append(attempt)

        return delay

    for task in RETRIES:
        monkeypatch.setattr(task, "delay", queue(task))
    return retries


@pytest.fixture
def delete_failing(
    observe_project, user, monkeypatch, queued, django_capture_on_commit_callbacks
):
    """Delete one trace while a step of the cascade after it is down: the
    delete still answers. Returns the one retry it queued."""

    def run(trace_id, module, step):
        with (
            _down(monkeypatch, module, step),
            django_capture_on_commit_callbacks(execute=True),
        ):
            answer = trace_delete.delete_traces(
                observe_project,
                [trace_id],
                actor=user,
                source=trace_delete.SOURCE_OBSERVE_UI,
            )
        assert answer == ([trace_id], [])
        (retry,) = queued
        queued.clear()
        return retry

    return run


def _transcript(client, project, unit_id):
    return client.get(
        "/tracer/topics/transcript/",
        {"project_id": str(project.id), "unit_id": unit_id, "lens": "want"},
    )


@pytest.mark.parametrize(
    ("module", "step"),
    [
        (analysis_retention, "retire_analysis_sources"),
        (collector_tombstones, "session_ids_of_traces"),
        (analysis_retention, "_session_aliases"),
    ],
    ids=["removal", "session-ids", "merged-ids"],
)
def test_a_cascade_that_failed_serves_nothing_and_its_retry_finishes(
    observe_project, auth_client, delete_failing, module, step
):
    """The spans are gone and the reading is still stored until the queued
    retry runs. The retry is given the traces only and finds the session,
    also when the first try could not ask ClickHouse for it."""
    live(observe_project)
    session_id = str(uuid.uuid4())
    trace_id = _trace(observe_project, session_id)
    read = _read(observe_project, session_id, words="Private words")

    retry = delete_failing(trace_id, module, step)

    _assert_kept(read)
    response = _transcript(auth_client, observe_project, session_id)
    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    assert "Private words" not in response.content.decode()

    retry()
    _assert_gone(read)


def _marking(monkeypatch) -> list:
    """The traces whose own ClickHouse rows a cascade marks from here on, a
    call at a time."""
    marked: list = []
    monkeypatch.setattr(
        collector_tombstones,
        "tombstone_trace_rows",
        lambda project_id, trace_ids, *, written_before: marked.append(trace_ids),
    )
    return marked


def test_traces_whose_own_rows_cannot_be_marked_hold_up_no_reading(
    observe_project, delete_failing, monkeypatch
):
    """What was read of the session does not wait for the rows. Those are left
    to the retry that outlasts an outage, which marks them and touches nothing
    begun since."""
    session_id = str(uuid.uuid4())
    trace_id = _trace(observe_project, session_id)
    read = _read(observe_project, session_id)

    retry = delete_failing(trace_id, collector_tombstones, "tombstone_trace_rows")

    _assert_gone(read)
    fenced = _generation(observe_project)
    marked = _marking(monkeypatch)
    retry()
    assert marked == [[trace_id]]
    assert _generation(observe_project) == fenced


def test_sessions_that_cannot_be_looked_up_leave_no_trace_row_unmarked(
    observe_project, delete_failing, monkeypatch
):
    marked = _marking(monkeypatch)
    trace_id = _trace(observe_project, str(uuid.uuid4()))

    delete_failing(trace_id, collector_tombstones, "session_ids_of_traces")

    assert marked == [[trace_id]]


def test_a_topics_list_holds_no_word_of_what_was_deleted(
    observe_project, auth_client, delete_failing
):
    """The spans are gone and the reading waits for the retry: the session is
    no row of its topic, though it is still counted. One whose text has aged
    out was not deleted and keeps its reading's words."""
    live(observe_project)
    refunds = topic(observe_project, "Late refunds")
    for n, words in enumerate(("Deleted words", "Kept words", "Aged words"), start=1):
        quotes = [{"quote": words, "turn": 1}]
        listed.reading(
            observe_project,
            refunds,
            n,
            hours_ago=n,
            outcome="unresolved",
            broke_turn=1,
            quotes=quotes,
            want=words,
        )
    trace_id = _trace(observe_project, listed.sid(1))
    _trace(observe_project, listed.sid(2))
    delete_failing(trace_id, collector_tombstones, "session_ids_of_traces")

    for query in (
        {"kind": "all"},
        {"kind": "all", "words": "true"},
        {"kind": "ended_badly"},
        {"kind": "examples"},
    ):
        response = listed.read(auth_client, observe_project, refunds.id, **query)
        body = response.content.decode()
        assert response.status_code == status.HTTP_200_OK, body
        result = response.json()["result"]
        assert [row["unit_id"] for row in result["rows"]] == [
            listed.sid(2),
            listed.sid(3),
        ]
        assert result["total"] == 3
        assert "Deleted words" not in body
        assert "Kept words" in body and "Aged words" in body


def _reported(project, session_id) -> InsightRun:
    """A finished report that read the session."""
    _, run, unit = report(project, timezone.now())
    unit.unit_id = session_id
    unit.metrics = {"source_session_ids": [session_id]}
    unit.save(update_fields=["unit_id", "metrics"])
    return run


def test_a_failed_look_up_of_merged_ids_takes_nothing_else_and_is_retried(
    observe_project, delete_failing, monkeypatch
):
    """The session is stored under the id it was merged into. While ClickHouse
    can't say so nothing is known to come from the deleted trace, so nothing
    goes; the retry takes what was read of the session, and only that."""
    session_id, merged, other_id = (str(uuid.uuid4()) for _ in range(3))
    trace_id = _trace(observe_project, session_id)
    read, other = _read(observe_project, merged), _read(observe_project, other_id)
    run, other_run = (_reported(observe_project, of) for of in (merged, other_id))

    retry = delete_failing(trace_id, analysis_retention, "_session_aliases")

    for kept in (read, other):
        _assert_kept(kept)
    assert _gone([run, other_run]) == {False}

    monkeypatch.setattr(
        analysis_retention,
        "_session_aliases",
        lambda ids: {session_id: merged, merged: merged},
    )
    retry()
    _assert_gone(read)
    _assert_kept(other)
    assert [_gone([row]) for row in (run, other_run)] == [{True}, {False}]


@pytest.mark.parametrize(
    ("module", "step"),
    [
        (collector_tombstones, "session_ids_of_traces"),
        (analysis_retention, "_session_aliases"),
    ],
    ids=["session-ids", "merged-ids"],
)
def test_what_is_found_by_trace_id_goes_at_once_whatever_the_session_read_says(
    observe_project,
    organization,
    user,
    custom_eval_config,
    delete_failing,
    module,
    step,
):
    """Eval results, scores, annotations, comments and the copies read by
    trace need no session, so they never wait for one to be found."""
    session_id, span_id = str(uuid.uuid4()), uuid.uuid4().hex[:16]
    trace_id = _trace(observe_project, session_id)
    task = EvalTask.objects.create(
        project=observe_project,
        name="Answers",
        filters={},
        sampling_rate=100,
        run_type=RunType.HISTORICAL,
        row_type="traces",
        status=EvalTaskStatus.COMPLETED,
    )
    label = AnnotationsLabels.no_workspace_objects.create(
        organization=organization,
        workspace=observe_project.workspace,
        project=observe_project,
        name="quality",
        type="numeric",
        settings={"min": 0, "max": 1, "step_size": 0.1, "display_type": "slider"},
    )
    rows = [
        EvalLogger.objects.create(
            trace_id=trace_id,
            observation_span_id=span_id,
            custom_eval_config=custom_eval_config,
            target_type=EvalTargetType.TRACE,
            output_float=0.2,
            eval_task_id=str(task.id),
        ),
        Score.no_workspace_objects.create(
            source_type="trace",
            trace_id=trace_id,
            label=label,
            value={"value": 0.7},
            organization=organization,
            workspace=observe_project.workspace,
            tracer_project_id=observe_project.id,
        ),
        TraceAnnotation.objects.create(
            trace_id=trace_id, annotation_label=label, annotation_value_float=0.7
        ),
        ObserveComment.objects.create(
            organization=organization,
            workspace=observe_project.workspace,
            project=observe_project,
            target_type="trace",
            target_id=trace_id,
            author=user,
            body="Look at this one",
        ),
        *_read_by_trace(observe_project, trace_id, session_id),
    ]
    read = _read(observe_project, session_id)

    retry = delete_failing(trace_id, module, step)

    assert _gone(rows) == {True}
    _assert_kept(read)
    retry()
    _assert_gone(read)


def test_the_worker_that_runs_the_retries_knows_them():
    """A queued retry is a name: one no activity module registers is started
    and never runs."""
    assert TEMPORAL_ACTIVITY_MODULES.count(trace_delete_cascade.__name__) == 1


@pytest.mark.parametrize("task", WAITS_FOR_CLICKHOUSE, ids=lambda task: task.__name__)
def test_a_retry_that_waits_for_clickhouse_outlasts_a_long_outage(task):
    """Nothing else knows what is left to remove, so the last try comes many
    hours after the delete, and before the job's workflow is ended."""
    limits = {name: task._metadata[name] for name in ("max_retries", "retry_delay")}
    policy = _resolve_retry_policy(
        TaskRunnerInput(activity_name=task.__name__, args=[], kwargs={}, **limits)
    )
    wait, waited = policy.initial_interval, timedelta()
    for _ in range(policy.maximum_attempts - 1):
        waited += wait
        wait = min(wait * policy.backoff_coefficient, policy.maximum_interval)
    assert timedelta(hours=8) < waited < timedelta(hours=12)


def _generation(project) -> int:
    return analysis_retention.source_generation(project.id)


@pytest.mark.parametrize(
    ("module", "step", "fences"),
    [
        (analysis_retention, "retire_analysis_sources", 1),
        (collector_tombstones, "tombstone_trace_rows", 0),
        (collector_tombstones, "session_ids_of_traces", 0),
        (analysis_retention, "_session_aliases", 0),
    ],
    ids=["removal", "trace-rows", "session-ids", "merged-ids"],
)
def test_work_begun_since_the_delete_goes_on_through_every_retry(
    observe_project, delete_failing, monkeypatch, module, step, fences
):
    """An Ask run over another session, begun since the delete and still
    reading, is ended neither by a retry that fails nor by the one that
    finishes. The project's generation, whose change ends the reports and
    Topics batches being read, moves once for the delete, never again."""
    session_id = str(uuid.uuid4())
    trace_id = _trace(observe_project, session_id)
    read = _read(observe_project, session_id)
    reading_before, _, _ = instant(observe_project, timezone.now())
    was = _generation(observe_project)

    retry = delete_failing(trace_id, module, step)
    reading_since, _, _ = instant(observe_project, timezone.now(), unit="sessions")
    since = _generation(observe_project)
    assert since + fences == was + 1

    with _down(monkeypatch, module, step), pytest.raises(ConnectionError):
        retry()
    assert _gone([reading_since]) == {False}
    assert _generation(observe_project) == since

    retry()
    _assert_gone(read)
    assert _gone([reading_before]) == {True}
    assert _gone([reading_since]) == {False}
    assert _generation(observe_project) == was + 1


def test_a_retry_that_cannot_find_the_sessions_leaves_only_them_to_the_next(
    observe_project, delete_failing, queued, monkeypatch
):
    """The retry has removed what is found by trace id and can't ask
    ClickHouse for the session: it is not run again from the start."""
    session_id = str(uuid.uuid4())
    trace_id = _trace(observe_project, session_id)
    read = _read(observe_project, session_id)
    of_trace = _read_by_trace(observe_project, trace_id, session_id)
    retry = delete_failing(trace_id, analysis_retention, "retire_analysis_sources")

    with _down(monkeypatch, collector_tombstones, "session_ids_of_traces"):
        retry()

    assert _gone(of_trace) == {True}
    _assert_kept(read)
    (rest,) = queued
    # The same trace sent again, and read again.
    again = store.upsert_fact(observe_project, "traces", trace_id)
    fenced = _generation(observe_project)
    rest()
    _assert_gone(read)
    assert _gone([again]) == {False}
    assert _generation(observe_project) == fenced


def test_sessions_that_cannot_be_left_to_a_retry_of_their_own_are_not_forgotten(
    observe_project, delete_failing, monkeypatch
):
    """Neither ClickHouse nor the job queue answers: the delete, and then each
    try of its retry, leaves the whole cascade to be run again."""
    session_id = str(uuid.uuid4())
    trace_id = _trace(observe_project, session_id)
    read = _read(observe_project, session_id)
    look_up = (collector_tombstones, "session_ids_of_traces")
    alone = (trace_delete_cascade.retire_ch_only_session_copies_task, "delay")

    with _down(monkeypatch, *alone):
        retry = delete_failing(trace_id, *look_up)
        with _down(monkeypatch, *look_up), pytest.raises(ConnectionError):
            retry()
    _assert_kept(read)

    retry()
    _assert_gone(read)


def _row_deleted(project, trace_id) -> bool:
    """Whether the trace's own row in the ClickHouse ``traces`` table is
    marked deleted."""
    (row,) = (
        V2AnalyticsQueryService()
        .execute_ch_query(
            "SELECT argMax(is_deleted, _version) AS gone FROM traces"
            " WHERE project_id = %(project_id)s AND id = %(trace_id)s GROUP BY id",
            {"project_id": str(project.id), "trace_id": trace_id},
        )
        .data
    )
    return bool(row["gone"])


@pytest.mark.parametrize("sessions_too", [False, True], ids=["row", "row-and-sessions"])
def test_a_trace_row_that_cannot_be_marked_holds_nothing_back_and_is_retried(
    observe_project, delete_failing, monkeypatch, sessions_too
):
    """The trace's own ClickHouse row comes after everything Postgres holds of
    it. While it can't be marked, what was read of the session still goes: at
    once, or, when ClickHouse can't name the session either, with the long
    retry, which marks the row too. No retry ends work begun since."""
    session_id = str(uuid.uuid4())
    trace_id = _trace(observe_project, session_id)
    row = {"id": trace_id, "project_id": observe_project.id, "name": "chat"}
    seed_ch_traces([SimpleNamespace(**row)])
    read = _read(observe_project, session_id)
    of_trace = _read_by_trace(observe_project, trace_id, session_id)
    was = _generation(observe_project)
    mark = (collector_tombstones, "tombstone_trace_rows")

    if sessions_too:
        with _down(monkeypatch, collector_tombstones, "session_ids_of_traces"):
            retry = delete_failing(trace_id, *mark)
        _assert_kept(read)
    else:
        retry = delete_failing(trace_id, *mark)
        _assert_gone(read)
    assert retry.__name__ in {task.__name__ for task in WAITS_FOR_CLICKHOUSE}
    assert _gone(of_trace) == {True}
    assert _row_deleted(observe_project, trace_id) is False
    since, _, _ = instant(observe_project, timezone.now())

    with _down(monkeypatch, *mark), pytest.raises(ConnectionError):
        retry()
    _assert_gone(read)
    assert _row_deleted(observe_project, trace_id) is False

    retry()
    assert _row_deleted(observe_project, trace_id) is True
    assert _gone([since]) == {False}
    assert _generation(observe_project) == was + 1


@pytest.mark.parametrize("where", ["clickhouse", "postgres"])
def test_a_retry_keeps_what_topics_read_since_the_delete(
    observe_project, delete_failing, monkeypatch, where
):
    """Once the delete has fenced the project, a reading begun before it can't
    be stored: one made since is of what is left of the session, and the sweep
    would not read it again. It stays with its places, whether its row is new
    or the one that was there, under whichever id. The session's older
    reading goes, and so does every older quote."""
    session = TraceSession.objects.create(project=observe_project)
    session_id, merged, unread = str(session.id), *(str(uuid.uuid4()) for _ in "ab")
    trace_id = _stored(observe_project, session, where)
    reads = [_read(observe_project, of) for of in (session_id, merged, unread)]

    retry = delete_failing(trace_id, analysis_retention, "_session_aliases")
    again = []
    for of in (session_id, merged):
        fact = store.upsert_fact(observe_project, "sessions", of, summary="Left")
        place = {"assigned_by": "centroid", "taxonomy_version": 1}
        store.assign(observe_project, "want", fact, None, **place)
        dot = {"project": observe_project, "lens": "want", "fact": fact, "unit_id": of}
        if not TopicMapPoint.objects.filter(**dot, deleted=False).exists():
            TopicMapPoint.objects.create(**dot)
        again.append(fact)
    # Only a delete that knew the session removed its first reading.
    assert (again[0].pk != reads[0].fact.pk) is (where == "postgres")
    assert again[1].pk == reads[1].fact.pk

    aliases = dict.fromkeys((session_id, merged, unread), merged)
    monkeypatch.setattr(analysis_retention, "_session_aliases", lambda ids: aliases)
    retry()

    live = store.facts(observe_project).values_list("unit_id", "summary")
    assert sorted(live) == sorted([(session_id, "Left"), (merged, "Left")])
    for model in (TopicAssignment, TopicMapPoint):
        rows = model.objects.filter(project=observe_project, deleted=False)
        assert sorted(rows.values_list("unit_id", flat=True)) == sorted(
            [session_id, merged]
        )
    _assert_gone(reads[2])
    for read in reads:
        read.item.refresh_from_db()
        assert read.item.quotes == []


def test_a_retry_keeps_what_was_asked_of_the_session_since_the_delete(
    observe_project, delete_failing, monkeypatch
):
    """An Ask run or a report begun once the spans were gone read only what
    is left of the session; one begun while they were being deleted may have
    read them. So may Topics' reading, stored later but before the retry
    fences the project: it goes."""
    session_id = str(uuid.uuid4())
    trace_id, _ = (_trace(observe_project, session_id) for _ in range(2))
    made = {}

    def make(when):
        ask = _asked(observe_project, "sessions", session_id, session_id)
        made[when] = [ask, _reported(observe_project, session_id)]

    write = collector_tombstones.tombstone_spans

    def writing(*args, **kwargs):
        make("during")
        return write(*args, **kwargs)

    make("before")
    monkeypatch.setattr(collector_tombstones, "tombstone_spans", writing)
    retry = delete_failing(trace_id, analysis_retention, "retire_analysis_sources")
    make("after")
    reading = store.upsert_fact(observe_project, "sessions", session_id)

    retry()

    kept = {
        when: [not type(row)._base_manager.get(pk=row.pk).deleted for row in rows]
        for when, rows in made.items()
    }
    assert kept == {
        "before": [False, False],
        "during": [False, False],
        "after": [True, True],
    }
    assert TopicSessionFact._base_manager.get(pk=reading.pk).deleted


@pytest.mark.parametrize(
    "spelled",
    [str, lambda trace_id: uuid.UUID(trace_id).hex, str.upper],
    ids=["stored", "hex", "upper-case"],
)
def test_a_deleted_trace_is_not_shown_by_any_spelling_of_its_id(
    observe_project, auth_client, spelled
):
    """Its reading is found by any spelling, and so are its spans: read while
    it is there, and known to be deleted once it is not."""
    live(observe_project, unit="traces")
    trace_id = _trace(observe_project, None)
    store.upsert_fact(observe_project, "traces", trace_id, summary="Private words")

    shown = _transcript(auth_client, observe_project, spelled(trace_id))
    assert shown.status_code == status.HTTP_200_OK, shown.content
    assert shown.json()["result"]["text_missing"] is False

    collector_tombstones.tombstone_spans(observe_project.id, [trace_id], limit=10)

    gone = _transcript(auth_client, observe_project, spelled(trace_id))
    assert gone.status_code == status.HTTP_404_NOT_FOUND, gone.content
    assert "Private words" not in gone.content.decode()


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


def test_a_whole_list_is_checked_with_one_look_at_each_store(
    observe_project, monkeypatch
):
    """Each session by itself, under every id it is stored under: one merged
    into an id with a live span is there."""
    deleted, kept, merged, aged = (str(uuid.uuid4()) for _ in range(4))
    under = str(uuid.uuid4())
    traces = [_trace(observe_project, of) for of in (deleted, merged)]
    for of in (kept, under):
        _trace(observe_project, of)
    collector_tombstones.tombstone_spans(observe_project.id, traces, limit=10)
    asked = []
    read = collector_tombstones.span_counts

    def counted(*args, **kwargs):
        asked.append(kwargs)
        return read(*args, **kwargs)

    monkeypatch.setattr(collector_tombstones, "span_counts", counted)
    monkeypatch.setattr(
        analysis_retention,
        "_session_aliases",
        lambda ids: {**{one: one for one in ids}, merged: under, under: under},
    )
    ids = [deleted, kept, merged, aged]

    def gone(**kwargs):
        return transcript.deleted_units(observe_project.id, "sessions", ids, **kwargs)

    assert gone() == {deleted}
    assert len(asked) == 1
    # Those whose text was just read are not asked about, nor is nobody.
    assert gone(live=[deleted, kept, merged, aged]) == set()
    assert transcript.deleted_units(observe_project.id, "sessions", []) == set()
    assert len(asked) == 1
    assert transcript.deleted_units(observe_project.id, "traces", traces) == set(traces)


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


def test_a_sessions_deleted_traces_are_those_with_no_live_span(observe_project):
    session_id, moved_to = str(uuid.uuid4()), str(uuid.uuid4())
    gone = sorted(_trace(observe_project, session_id) for _ in range(3))
    span = {"id": uuid.uuid4().hex[:16], "start_time": timezone.now()}
    moved = _trace(observe_project, session_id, **span)
    _trace(observe_project, moved_to, trace_id=moved, **span)
    sent_again = _trace(observe_project, session_id)
    _trace(observe_project, session_id)

    def deleted(of, project_id=observe_project.id, **page):
        return collector_tombstones.deleted_traces_of_sessions(
            project_id, [of], **{"limit": 10, **page}
        )

    assert deleted(session_id) == deleted(moved_to) == []
    project_id = observe_project.id
    collector_tombstones.tombstone_spans(project_id, [*gone, sent_again], limit=10)
    _trace(observe_project, session_id, trace_id=sent_again)

    assert deleted(session_id) == gone
    assert deleted(session_id, limit=2) == gone[:2]
    assert deleted(session_id, limit=2, after=gone[1]) == gone[2:]
    assert deleted(session_id, uuid.uuid4()) == []
    # A span that moved is part of the session it is in now.
    assert deleted(moved_to) == []
    collector_tombstones.tombstone_spans(project_id, [moved], limit=10)
    assert deleted(moved_to) == [moved]
    assert deleted(session_id) == gone


# ─── Eval results of a session deleted whole ─────────────────────────────────
def _scored(task, config, *, trace_id=None, session_id=None) -> EvalLogger:
    """What the task stored of a trace, or of a session as a whole."""
    if session_id:
        on = {"trace_session_id": session_id, "target_type": EvalTargetType.SESSION}
    else:
        on = {
            "trace_id": trace_id,
            "observation_span_id": uuid.uuid4().hex[:16],
            "target_type": EvalTargetType.TRACE,
        }
    return EvalLogger.objects.create(
        custom_eval_config=config,
        output_float=0.2,
        eval_explanation="The refund never arrived",
        eval_task_id=str(task.id),
        **on,
    )


def _task(project, unit) -> EvalTask:
    """An eval task that is no Ask run: a delete does not end it."""
    return EvalTask.objects.create(
        project=project,
        name="Answers",
        filters={},
        sampling_rate=100,
        run_type=RunType.CONTINUOUS,
        row_type=unit,
        status=EvalTaskStatus.RUNNING,
    )


def _asked_of(project, unit) -> EvalTask:
    """An Ask run that ended before the delete, for another reason."""
    task = _asked(project, unit, str(uuid.uuid4()), str(uuid.uuid4()))
    analysis_retention._retire_instant_task(
        task.id, organization_id=project.organization_id
    )
    return task


@pytest.fixture
def delete_in_app(
    observe_project,
    auth_client,
    monkeypatch,
    queued,
    django_capture_on_commit_callbacks,
):
    """Delete a session no Postgres row knows in the app, which queues the job
    for its spans."""
    task = span_tombstones.tombstone_session_spans_task

    def apply_async(args, **options):
        queued.append(lambda: task._original_func(*args))

    monkeypatch.setattr(task, "apply_async", apply_async)

    def run(session_id):
        row = SimpleNamespace(project_id=observe_project.id, id=session_id, name="s")
        seed_ch_trace_sessions([row])
        with django_capture_on_commit_callbacks(execute=True):
            response = auth_client.delete(f"/tracer/trace-session/{session_id}/")
        assert response.status_code == status.HTTP_204_NO_CONTENT, response.content
        assert len(queued) == 1

    return run


def _work(queued) -> None:
    """Run every queued job once, and those they queue. A job that fails stays
    queued, since the worker runs it again."""
    failed = []
    while queued:
        job = queued.pop(0)
        try:
            job()
        except (ConnectionError, RuntimeError):
            failed.append(job)
    queued.extend(failed)


@pytest.mark.parametrize("stored_by", [_task, _asked_of], ids=["eval-task", "ask-run"])
def test_a_session_deleted_in_the_app_leaves_no_result_on_it_or_on_its_traces(
    observe_project,
    organization,
    user,
    custom_eval_config,
    delete_in_app,
    queued,
    monkeypatch,
    stored_by,
):
    """Once its spans are gone, what was scored of them goes, however many
    pages of traces there are, and nothing of another session or of a project
    that uses the same ids. It ends no work begun since the delete."""
    monkeypatch.setattr(trace_delete, "_RESULTS_TRACES", 2)
    session_id, other_id = str(uuid.uuid4()), str(uuid.uuid4())
    trace_ids = [_trace(observe_project, session_id) for _ in range(5)]
    other_trace = _trace(observe_project, other_id)
    of_traces, of_sessions = (
        stored_by(observe_project, unit) for unit in ("traces", "sessions")
    )
    foreign = _task(elsewhere(organization, user), "traces")

    def scored(task, **on):
        return _scored(task, custom_eval_config, **on)

    results = [scored(of_traces, trace_id=trace_id) for trace_id in trace_ids]
    results.append(scored(of_sessions, session_id=session_id))
    others = [
        scored(of_traces, trace_id=other_trace),
        scored(of_sessions, session_id=other_id),
        scored(foreign, trace_id=trace_ids[0]),
        scored(foreign, session_id=session_id),
    ]

    delete_in_app(session_id)
    fenced = _generation(observe_project)
    _work(queued)

    assert queued == []
    assert _gone(results) == {True}
    assert _gone(others) == {False}
    assert _generation(observe_project) == fenced


@pytest.mark.parametrize(
    ("module", "step"),
    [
        (collector_tombstones, "live_span_counts"),
        (trace_delete_cascade.retire_session_results_task, "delay"),
        (collector_tombstones, "deleted_traces_of_sessions"),
    ],
    ids=["spans-recounted", "results-queued", "results-swept"],
)
def test_a_session_job_that_stops_after_its_tombstones_is_finished_by_its_retry(
    observe_project,
    custom_eval_config,
    delete_in_app,
    queued,
    monkeypatch,
    module,
    step,
):
    """The traces are no longer part of the session once their spans are
    tombstones, so the retry finds them by those."""
    session_id = str(uuid.uuid4())
    trace_id = _trace(observe_project, session_id)
    task = _task(observe_project, "traces")
    result = _scored(task, custom_eval_config, trace_id=trace_id)
    delete_in_app(session_id)

    with _down(monkeypatch, module, step):
        _work(queued)
    live_now = collector_tombstones.live_span_counts(observe_project.id, [trace_id])
    assert live_now == {}
    assert _gone([result]) == {False}
    assert len(queued) == 1

    _work(queued)
    assert queued == []
    assert _gone([result]) == {True}


def test_results_left_for_a_retry_go_without_what_was_sent_since_the_delete(
    observe_project, custom_eval_config, delete_in_app, queued, monkeypatch
):
    """The customer's agent goes on under the same session id while the
    session's old results wait to be removed. The job for the spans takes
    whatever the session holds, so it is not run again for them, and what was
    scored since stays, of the new trace and of the session."""
    session_id = str(uuid.uuid4())
    of_traces, of_sessions = (
        _task(observe_project, unit) for unit in ("traces", "sessions")
    )

    def scored():
        trace_id = _trace(observe_project, session_id)
        return trace_id, [
            _scored(of_traces, custom_eval_config, trace_id=trace_id),
            _scored(of_sessions, custom_eval_config, session_id=session_id),
        ]

    _, old = scored()
    delete_in_app(session_id)
    with _down(monkeypatch, collector_tombstones, "deleted_traces_of_sessions"):
        _work(queued)
    sent_since, since = scored()

    _work(queued)

    assert queued == []
    assert _gone(old) == {True}
    live_now = collector_tombstones.live_span_counts(observe_project.id, [sent_since])
    assert live_now == {sent_since: 1}
    assert _gone(since) == {False}


def test_a_deleted_sessions_results_go_a_batch_at_a_time(
    observe_project, custom_eval_config, delete_in_app, queued, monkeypatch
):
    """One trace can have any number of results. Each transaction takes the
    project, then a batch of them by id, the order in which every delete of
    results locks them. One that fails undoes only itself."""
    monkeypatch.setattr(trace_delete, "_RESULTS_BATCH", 2)
    session_id = str(uuid.uuid4())
    trace_id = _trace(observe_project, session_id)
    results = [
        _scored(_task(observe_project, "traces"), custom_eval_config, trace_id=trace_id)
        for _ in range(5)
    ]
    delete_in_app(session_id)
    remove, taken = entries.soft_delete_eval_results, []

    def failing_third(batch):
        taken.append(len(batch))
        if len(taken) == 3:
            raise ConnectionError("down")
        return remove(batch)

    monkeypatch.setattr(entries, "soft_delete_eval_results", failing_third)
    with CaptureQueriesContext(connection) as ran:
        _work(queued)

    assert taken == [2, 2, 1]
    left = EvalLogger.objects.filter(pk__in=[result.pk for result in results])
    assert left.count() == 1
    project, result = Project._meta.db_table, EvalLogger._meta.db_table
    locked = [
        (found[1], f'ORDER BY "{result}"."id" ASC' in found[0])
        for query in ran.captured_queries
        if (found := re.search(r'FROM "(\w+)".* FOR (NO KEY )?UPDATE', query["sql"]))
        and found[1] in (project, result)
    ]
    assert locked == [(project, False), (result, True)] * 2 + [(project, False)]

    _work(queued)
    assert _gone(results) == {True}


# ─── Scores of a session deleted whole ───────────────────────────────────────
@pytest.fixture
def score_on(observe_project, organization, user):
    """A maker of scores: ``score_on(trace_id=...)``, of the observe project
    unless told otherwise."""
    label = AnnotationsLabels.no_workspace_objects.create(
        organization=organization,
        workspace=observe_project.workspace,
        project=observe_project,
        name="quality",
        type="numeric",
        settings={"min": 0, "max": 1, "step_size": 0.1, "display_type": "slider"},
    )

    def make(**on) -> Score:
        return Score.no_workspace_objects.create(
            **{
                "source_type": next(iter(on)).removesuffix("_id"),
                "label": label,
                "annotator": user,
                "value": {"value": 0.7},
                "organization": organization,
                "workspace": observe_project.workspace,
                "tracer_project_id": observe_project.id,
                **on,
            }
        )

    return make


def _with_span(project, session_id) -> tuple[str, str]:
    """A collector trace of the session and the id of its span."""
    span_id = uuid.uuid4().hex[:16]
    return _trace(project, session_id, id=span_id), span_id


def test_a_session_deleted_in_the_app_leaves_no_score_on_it_its_traces_or_spans(
    observe_project,
    organization,
    user,
    score_on,
    delete_in_app,
    queued,
    monkeypatch,
):
    """However many pages of traces, spans and scores there are, and none of
    another session, of a project that uses the same ids or of no project."""
    for name in ("_RESULTS_TRACES", "_RESULTS_BATCH", "_SCORED_SPANS"):
        monkeypatch.setattr(trace_delete, name, 2)
    session_id, other_id = str(uuid.uuid4()), str(uuid.uuid4())
    traces = [_with_span(observe_project, session_id) for _ in range(5)]
    trace_id, span_id = traces[0]
    # A trace with more spans than are read at a time.
    more = [uuid.uuid4().hex[:16] for _ in range(4)]
    for one in more:
        _trace(observe_project, session_id, trace_id=trace_id, id=one)
    other_trace, other_span = _with_span(observe_project, other_id)
    foreign = {"tracer_project_id": elsewhere(organization, user).id}

    on_session = score_on(trace_session_id=session_id)
    going = [
        *(score_on(trace_id=trace) for trace, _ in traces),
        *(score_on(observation_span_id=span, trace_id=trace) for trace, span in traces),
        # Older ones, that do not name the trace of their span.
        *(score_on(observation_span_id=span) for _, span in traces),
        *(score_on(observation_span_id=one) for one in more),
    ]
    staying = [
        score_on(trace_session_id=other_id),
        score_on(trace_id=other_trace),
        score_on(observation_span_id=other_span),
        score_on(trace_id=trace_id, **foreign),
        score_on(observation_span_id=span_id, **foreign),
        score_on(trace_id=trace_id, tracer_project_id=None),
    ]

    delete_in_app(session_id)
    assert _gone([on_session]) == {True}
    fenced = _generation(observe_project)
    _work(queued)

    assert queued == []
    assert _gone(going) == {True}
    assert _gone(staying) == {False}
    assert _generation(observe_project) == fenced


@pytest.mark.parametrize(
    ("module", "step"),
    [
        (collector_tombstones, "deleted_traces_of_sessions"),
        (trace_delete, "_span_ids_of_traces"),
        (trace_delete, "_live_span_ids"),
    ],
    ids=["traces", "spans", "live-spans"],
)
def test_scores_clickhouse_could_not_name_go_with_the_retry(
    observe_project, score_on, delete_in_app, queued, monkeypatch, module, step
):
    """The job fails and stays queued. Its retry leaves alone what was given
    on the session since the delete."""
    session_id = str(uuid.uuid4())
    _, span_id = _with_span(observe_project, session_id)
    old = score_on(observation_span_id=span_id)
    delete_in_app(session_id)

    with _down(monkeypatch, module, step):
        _work(queued)
    assert _gone([old]) == {False}
    assert len(queued) == 1
    new_trace, new_span = _with_span(observe_project, session_id)
    since = [
        score_on(trace_session_id=session_id),
        score_on(trace_id=new_trace),
        score_on(observation_span_id=new_span),
    ]

    _work(queued)
    assert queued == []
    assert _gone([old]) == {True}
    assert _gone(since) == {False}


def test_a_live_trace_keeps_the_scores_on_a_span_id_a_deleted_one_had_too(
    observe_project, score_on, delete_in_app, queued
):
    """A span id is unique in its trace only. A score that names no trace may
    be of the live one, so it stays until no live span has the id."""
    session_id, other_id = str(uuid.uuid4()), str(uuid.uuid4())
    shared, both_gone = uuid.uuid4().hex[:16], uuid.uuid4().hex[:16]
    gone = _trace(observe_project, session_id, id=shared)
    live_trace = _trace(observe_project, other_id, id=shared)
    for _ in range(2):
        _trace(observe_project, session_id, id=both_gone)
    going = [
        score_on(observation_span_id=shared, trace_id=gone),
        score_on(observation_span_id=both_gone),
    ]
    staying = [
        score_on(observation_span_id=shared, trace_id=live_trace),
        score_on(observation_span_id=shared),
    ]

    delete_in_app(session_id)
    _work(queued)

    assert queued == []
    live_now = collector_tombstones.live_span_counts(
        observe_project.id, [gone, live_trace]
    )
    assert live_now == {live_trace: 1}
    assert _gone(going) == {True}
    assert _gone(staying) == {False}


def test_a_deleted_trace_leaves_the_score_of_a_live_one_on_the_same_span_id(
    observe_project, score_on, delete
):
    session_id, shared = str(uuid.uuid4()), uuid.uuid4().hex[:16]
    gone, live_trace = (
        _trace(observe_project, session_id, id=shared) for _ in range(2)
    )
    going = score_on(observation_span_id=shared, trace_id=gone)
    staying = score_on(observation_span_id=shared, trace_id=live_trace)

    delete("public-traces", session_id, [gone])

    assert _gone([going]) == {True}
    assert _gone([staying]) == {False}


def test_a_sessions_spans_are_read_only_for_scores_that_name_no_trace(
    observe_project, score_on, delete_in_app, queued, monkeypatch
):
    session_id = str(uuid.uuid4())
    trace_id, span_id = _with_span(observe_project, session_id)
    score = score_on(observation_span_id=span_id, trace_id=trace_id)
    delete_in_app(session_id)

    with _down(monkeypatch, trace_delete, "_span_ids_of_traces"):
        _work(queued)

    assert queued == []
    assert _gone([score]) == {True}


def test_scores_left_to_the_job_go_by_the_gate_and_then_the_project(
    observe_project, score_on, delete_in_app, queued, settings
):
    """The order in which every delete that takes scores locks them."""
    session_id = str(uuid.uuid4())
    trace_id, _ = _with_span(observe_project, session_id)
    score = score_on(trace_id=trace_id)
    delete_in_app(session_id)
    settings.FI_SESSIONS_PG_REVISIONS_ENABLED = True

    with CaptureQueriesContext(connection) as ran:
        _work(queued)

    assert _gone([score]) == {True}
    project_table = f'FROM "{Project._meta.db_table}"'
    steps = []
    for sql in (query["sql"] for query in ran.captured_queries):
        if "pg_advisory_xact_lock" in sql:
            steps.append("gate")
        elif project_table in sql and "FOR NO KEY UPDATE" in sql:
            steps.append("project")
    assert list(dict.fromkeys(steps)) == ["gate", "project"]


@pytest.mark.parametrize("where", ["clickhouse", "postgres"])
@pytest.mark.parametrize("stored_by", [_task, _asked_of], ids=["eval-task", "ask-run"])
def test_a_deleted_thread_leaves_no_result_on_the_session_as_a_whole(
    observe_project, organization, user, custom_eval_config, delete, where, stored_by
):
    session, other = (
        TraceSession.objects.create(project=observe_project) for _ in "ab"
    )
    for of in (session, session, other):
        _stored(observe_project, of, where)
    task = stored_by(observe_project, "sessions")
    foreign = _task(elsewhere(organization, user), "sessions")
    result, *others = (
        _scored(by, custom_eval_config, session_id=str(of.id))
        for by, of in ((task, session), (task, other), (foreign, session))
    )

    delete("public-thread", str(session.id), [])

    assert _gone([result]) == {True}
    assert _gone(others) == {False}


def test_a_thread_deleted_in_part_keeps_the_results_of_the_session(
    observe_project, custom_eval_config, key_client, monkeypatch
):
    """What is left of it is still a session, and deleting that finishes it."""
    session_id = str(uuid.uuid4())
    for _ in range(2):
        _trace(observe_project, session_id)
    task = _task(observe_project, "sessions")
    result = _scored(task, custom_eval_config, session_id=session_id)
    path = f"/tracer/public/v1/projects/{observe_project.id}/threads/{session_id}"
    remove, asked = public_query.delete_traces, []

    def failing_once(*args, **options):
        asked.append(args)
        if len(asked) == 2:
            raise ConnectionError("down")
        return remove(*args, **options)

    def post():
        return key_client.post(f"{path}/delete/", {"confirm": True}, format="json")

    monkeypatch.setattr(public_query, "CHUNK", 1)
    monkeypatch.setattr(public_query, "delete_traces", failing_once)

    assert post().status_code == status.HTTP_207_MULTI_STATUS
    assert _gone([result]) == {False}
    assert post().status_code == status.HTTP_200_OK
    assert _gone([result]) == {True}


def _mirrored(project, session, **fields) -> str:
    """One more trace of the session as the SDK stores it: a Postgres row, and
    its span in ClickHouse, whose tombstone a delete only queues."""
    row = Trace.objects.create(project=project, name="call", session=session, **fields)
    return _trace(project, str(session.id), trace_id=str(row.id))


@pytest.mark.parametrize(
    ("merged_holds", "goes"),
    [([], True), (["deleted"] * 2, True), (["deleted", "deleted", "live"], False)],
    ids=["nothing", "deleted-traces", "deleted-traces-and-a-live-one"],
)
def test_a_trace_whose_tombstones_are_only_queued_keeps_no_result_of_a_thread(
    observe_project, custom_eval_config, delete, queued, monkeypatch, merged_holds, goes
):
    """Postgres marks an SDK trace deleted at once, and ClickHouse shows its
    spans until a queued job has run. Neither the thread just deleted nor a
    trace deleted earlier under its other id counts as left: only a live
    trace there keeps what is stored under that id."""
    monkeypatch.setattr(trace_delete, "_RESULTS_TRACES", 1)
    thread, merged = (
        TraceSession.objects.create(project=observe_project) for _ in "ab"
    )
    trace_id = _mirrored(observe_project, thread)
    under_merged = {
        "deleted": lambda: _mirrored(observe_project, merged, deleted=True),
        # The last by id, past the deleted ones.
        "live": lambda: _trace(
            observe_project, str(merged.id), trace_id=str(uuid.UUID(int=2**128 - 1))
        ),
    }
    shown = [trace_id, *(under_merged[kind]() for kind in merged_holds)]
    task = _task(observe_project, "sessions")
    result = _scored(task, custom_eval_config, session_id=str(merged.id))
    aliases = dict.fromkeys((str(thread.id), str(merged.id)), str(merged.id))
    monkeypatch.setattr(analysis_retention, "_session_aliases", lambda ids: aliases)

    delete("public-thread", str(thread.id), [trace_id])

    live_now = collector_tombstones.live_span_counts(observe_project.id, shown)
    assert live_now == dict.fromkeys(shown, 1)
    assert queued == []
    assert _gone([result]) == {goes}


@pytest.mark.parametrize("left", [None, "merged", "own"], ids=["none", "one", "resent"])
def test_a_deleted_threads_results_under_a_merged_id_go_with_its_last_trace(
    observe_project, custom_eval_config, delete, queued, monkeypatch, left
):
    """The session was merged into another id, under which it was scored. While
    ClickHouse can't say so, what is stored under its own id still goes, and
    the retry finds the rest: unless a trace is left under the other id. A
    result stored since the delete is of the session sent again, and that one
    does not keep the older results."""
    session_id, merged = str(uuid.uuid4()), str(uuid.uuid4())
    trace_id = _trace(observe_project, session_id)
    if left == "merged":
        _trace(observe_project, merged)

    def scored():
        task = _task(observe_project, "sessions")
        return [
            _scored(task, custom_eval_config, session_id=of)
            for of in (session_id, merged)
        ]

    own, other = scored()
    with _down(monkeypatch, analysis_retention, "_session_aliases"):
        delete("public-thread", session_id, [trace_id])
    assert _gone([own]) == {True}
    assert _gone([other]) == {False}
    if left == "own":
        _trace(observe_project, session_id)
    since = scored()

    aliases = {session_id: merged, merged: merged}
    monkeypatch.setattr(analysis_retention, "_session_aliases", lambda ids: aliases)
    assert len(queued) == 2
    for retry in list(queued):
        retry()

    assert _gone([other]) == {left != "merged"}
    assert _gone(since) == {False}
