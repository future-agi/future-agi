"""A deleted project's stored data is marked deleted in the background.

These cases run without a ClickHouse server: with its reads off, or with the
functions of ``project_tombstones`` replaced. ``test_project_retirement_ch25``
runs the statements themselves.
"""

from __future__ import annotations

import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from io import StringIO
from threading import Event
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import pytest
from django.core.management import call_command
from django.db import OperationalError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from temporalio.client import ScheduleActionStartWorkflow

from accounts.models import Organization, User, Workspace
from integrations.transformers.langfuse_transformer import LangfuseTransformer
from model_hub.management.commands import backfill_score_tracer_project
from model_hub.models.annotation_queues import ItemAnnotation, QueueItem
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import Score
from model_hub.tests.test_span_score_writers_locators import (
    _make_span_queue_item,
    _make_text_label,
)
from simulate.models.agent_definition import AgentDefinition
from tfc.tests.lagging_replica import lagging_replica  # noqa: F401  (fixture)
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.project import Project
from tracer.models.project_retirement import ProjectRetirement
from tracer.models.trace import Trace
from tracer.models.trace_annotation import TraceAnnotation
from tracer.models.trace_session import TraceSession
from tracer.services import project_deletion, project_retirement, project_rows
from tracer.services.clickhouse import (
    oss_cdc_bootstrap,
    oss_cdc_source,
    oss_outbox_cdc,
)
from tracer.services.clickhouse.oss_cdc_inventory import PeerTarget
from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded
from tracer.services.clickhouse.tests.test_oss_outbox_cdc_pg import FakeClickHouse
from tracer.services.clickhouse.v2 import project_tombstones
from tracer.services.project_deletion import soft_delete_projects
from tracer.tests.test_source_deletion_fence import blocked_query, worker
from tracer.utils.langfuse_upsert import upsert_langfuse_trace

# Bound at import, before the fixture below replaces it.
clickhouse_configured = project_tombstones.clickhouse_configured

BUDGET = 60
STORED = (Trace, ObservationSpan, TraceSession, EvalLogger, Score)


@pytest.fixture(autouse=True)
def no_pause_postgres_only(monkeypatch, settings):
    """An install that keeps nothing in ClickHouse."""
    settings.CLICKHOUSE = {**settings.CLICKHOUSE, "CH_ENABLED": False}
    monkeypatch.setenv("CH25_TRACE_DUAL_WRITE", "false")
    monkeypatch.setattr(project_tombstones, "clickhouse_configured", lambda: False)
    monkeypatch.setattr(project_retirement, "_PAUSE_SECONDS", 0)


@pytest.fixture
def no_wait(monkeypatch):
    """The pass that checks the work follows at once."""
    monkeypatch.setattr(project_retirement, "_RECHECK_AFTER", timedelta(0))


@pytest.fixture
def clock(monkeypatch):
    """The run's clock, which only a test moves."""
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(
        project_retirement,
        "time",
        SimpleNamespace(monotonic=lambda: clock.now, sleep=lambda _seconds: None),
    )
    return clock


@pytest.fixture
def clickhouse(monkeypatch):
    """A ClickHouse that holds ``spans``, a list a day, and knows the owners in
    ``owners``: ``(table, column, source id, project id, disputed)``."""
    store = SimpleNamespace(spans={}, written=[], listed=[], owners=set(), asked=[])

    def next_day(_project_id, first, last):
        return min((day for day in store.spans if first <= day <= last), default=None)

    def keys(_project_id, _organization_id, hours, *, before, after=None):
        store.listed.append((hours, after))
        spans = [
            span
            for span in store.spans[hours.day]
            if after is None or span.place > tuple(after)
        ]
        last = spans[-1].place if spans else None
        return project_tombstones.SpanKeys(spans, last, False, False)

    def write(rows):
        store.written += rows

    def tombstones(_project_id, _organization_id, _hours, spans, *, before):
        return project_tombstones.SpanTombstones(list(spans), False)

    def owners(project_ids, _organization_id, read, source_ids):
        store.asked.append((read, tuple(project_ids)))
        return {
            (source_id, project_id, disputed)
            for table, column, source_id, project_id, disputed in store.owners
            if (table, column) == (read.table, read.column)
            and source_id in source_ids
            and project_id in project_ids
        }

    fakes = {
        "clickhouse_configured": lambda: True,
        "clickhouse_reads_enabled": lambda: True,
        "live_trace_page": lambda *_args, **_kwargs: project_tombstones.TracePage(
            [], None, False
        ),
        "next_span_day": next_day,
        "live_span_keys": keys,
        "span_tombstones": tombstones,
        "write_spans": write,
        "projects_of_sources": owners,
    }
    for name, fake in fakes.items():
        monkeypatch.setattr(project_tombstones, name, fake)
    return store


def _span(number):
    return project_tombstones.LiveSpan(
        ("llm", "svc", 1_798_000_000, f"trace-{number}", f"span-{number}"), number, 1
    )


def _project(name, organization, workspace):
    return Project.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )


def _label(project, *, names_project=True):
    return AnnotationsLabels.no_workspace_objects.create(
        name=f"label-{uuid.uuid4().hex[:8]}",
        type="numeric",
        settings={"min": 0, "max": 5, "step_size": 1, "display_type": "slider"},
        organization=project.organization,
        workspace=project.workspace,
        project=project if names_project else None,
    )


def _score(project, user, label, trace_id, *, names_project=True, span_id=None):
    return Score(
        source_type="trace" if trace_id else "observation_span",
        trace_id=trace_id,
        observation_span_id=span_id,
        tracer_project_id=project.id if names_project else None,
        label=label,
        value={"rating": 1.0},
        score_source="human",
        annotator=user,
        organization=project.organization,
        workspace=project.workspace,
    )


def _fill(project, user, eval_template, count):
    """``count`` rows of everything a project stores, by model."""
    now = timezone.now()
    traces = Trace.no_workspace_objects.bulk_create(
        [Trace(project=project, name=f"trace-{n}") for n in range(count)]
    )
    spans = ObservationSpan.no_workspace_objects.bulk_create(
        [
            ObservationSpan(
                id=f"span-{uuid.uuid4().hex[:16]}",
                project=project,
                trace=trace,
                name="root",
                observation_type="llm",
                start_time=now,
            )
            for trace in traces
        ]
    )
    sessions = TraceSession.no_workspace_objects.bulk_create(
        [TraceSession(project=project, name=f"session-{n}") for n in range(count)]
    )
    config = CustomEvalConfig.no_workspace_objects.create(
        name=f"Quality-{uuid.uuid4().hex[:8]}",
        project=project,
        eval_template=eval_template,
        config={},
        mapping={},
        filters={},
    )
    evaluations = EvalLogger.no_workspace_objects.bulk_create(
        [
            EvalLogger(
                trace=span.trace,
                observation_span=span,
                custom_eval_config=config,
                output_float=0.5,
            )
            for span in spans
        ]
    )
    label = _label(project)
    scores = Score.no_workspace_objects.bulk_create(
        [_score(project, user, label, trace.id) for trace in traces]
    )
    return {
        Trace: [row.pk for row in traces],
        ObservationSpan: [row.pk for row in spans],
        TraceSession: [row.pk for row in sessions],
        EvalLogger: [row.pk for row in evaluations],
        Score: [row.pk for row in scores],
    }


def _live(stored):
    """How many of the ``_fill`` rows are live, by model."""
    return {
        model: model._base_manager.filter(pk__in=ids, deleted=False).count()
        for model, ids in stored.items()
    }


def _each(count):
    return dict.fromkeys(STORED, count)


def _delete(project):
    with patch("tracer.services.project_deletion.publish_project_invalidation"):
        soft_delete_projects(
            Project.no_workspace_objects.filter(pk=project.pk), "observe"
        )


def _job(project):
    return ProjectRetirement.objects.get(pk=project.pk)


def _deleted(row):
    return type(row)._base_manager.get(pk=row.pk).deleted


def _make_due(project):
    ProjectRetirement.objects.filter(pk=project.pk).update(due_at=timezone.now())


def _an_hour_later(project):
    """The project was deleted an hour earlier than it was, and is due."""
    earlier = _job(project).cutoff - timedelta(hours=1)
    Project._base_manager.filter(pk=project.pk).update(deleted_at=earlier)
    ProjectRetirement.objects.filter(pk=project.pk).update(
        cutoff=earlier, due_at=timezone.now()
    )


def _restore(project):
    Project._base_manager.filter(pk=project.pk).update(deleted=False, deleted_at=None)


def _elsewhere(operation):
    """Run ``operation`` on a connection of its own; what it returns."""
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(worker, operation, Event(), []).result(timeout=15)


def _at_the_last_look(monkeypatch, look):
    """``look(job, exists)`` answers for the read that ends a pass; ``exists``
    is that read."""
    stamped_scores = project_retirement._stamped_scores

    def rows_of(job):
        rows = stamped_scores(job)
        exists = rows.exists
        monkeypatch.setattr(rows, "exists", lambda: look(job, exists))
        return rows

    monkeypatch.setattr(project_retirement, "_stamped_scores", rows_of)


def _score_without_a_project(project, user):
    """A stored score on a trace that Postgres does not know."""
    label = _label(project, names_project=False)
    score = _score(project, user, label, uuid.uuid4(), names_project=False)
    score.save()
    return score


@pytest.fixture
def other_project(organization, workspace):
    """Another project of the same organization and workspace."""
    return _project("Neighbour", organization, workspace)


@pytest.fixture
def other_organization_project(db):
    """A project of another organization, and that organization's user."""
    organization = Organization.objects.create(name="Other organization")
    workspace = Workspace.objects.create(
        name="Other workspace", organization=organization
    )
    user = User.objects.create(
        email=f"other-{uuid.uuid4().hex[:8]}@example.com", organization=organization
    )
    return _project("Elsewhere", organization, workspace), user


@pytest.mark.unit
@pytest.mark.django_db
def test_a_deletion_records_its_work_with_the_deletion_time(observe_project):
    _delete(observe_project)

    observe_project.refresh_from_db()
    job = _job(observe_project)
    assert job.organization_id == observe_project.organization_id
    assert job.cutoff == observe_project.deleted_at
    assert job.finished_at is None


@pytest.mark.unit
@pytest.mark.django_db
def test_a_deletion_that_rolls_back_records_nothing(
    observe_project, user, eval_template
):
    stored = _fill(observe_project, user, eval_template, 2)

    def delete_and_fail():
        with transaction.atomic():
            _delete(observe_project)
            raise RuntimeError("rolled back")

    with pytest.raises(RuntimeError, match="rolled back"):
        delete_and_fail()

    assert not ProjectRetirement.objects.exists()
    assert _live(stored) == _each(2)


@pytest.mark.django_db(transaction=True)
def test_every_locked_project_gets_its_work_whatever_a_replica_shows(
    observe_project,
    organization,
    workspace,
    settings,
    lagging_replica,  # noqa: F811
):
    settings.READ_REPLICA_OPT_IN = ["Project"]
    lagging_replica.freeze()
    unseen = _project("Too new for the replica", organization, workspace)
    both = {observe_project.pk, unseen.pk}
    projects = Project.no_workspace_objects.filter(pk__in=both)
    # What an ordinary read of the same projects returns now.
    assert set(projects.values_list("pk", flat=True)) == {observe_project.pk}

    with patch("tracer.services.project_deletion.publish_project_invalidation"):
        ids = soft_delete_projects(projects, "observe")

    assert set(ids) == {str(pk) for pk in both}
    stored = Project._base_manager.using("default").filter(pk__in=both)
    assert set(stored.values_list("deleted", flat=True)) == {True}
    work = ProjectRetirement.objects.values_list("project_id", "organization_id")
    assert set(work) == {(pk, organization.pk) for pk in both}


@pytest.mark.unit
@pytest.mark.django_db
def test_a_small_project_is_done_at_once_and_checked_later(
    observe_project, user, eval_template
):
    stored = _fill(observe_project, user, eval_template, 3)

    _delete(observe_project)

    assert _live(stored) == _each(0)
    # Nothing is left, but rows may still be on their way.
    nothing = {"projects": 1, "rows": 0, "finished": 0, "failed": 0}
    assert project_retirement.run_due(BUDGET) == nothing
    job = _job(observe_project)
    assert job.finished_at is None and job.due_at > timezone.now()
    # Not due yet, so nothing takes it.
    assert project_retirement.run_due(BUDGET)["projects"] == 0

    _an_hour_later(observe_project)
    assert project_retirement.run_due(BUDGET) == {**nothing, "finished": 1}
    assert _job(observe_project).finished_at is not None


@pytest.mark.unit
@pytest.mark.django_db
def test_the_request_and_the_background_keep_the_same_late_rows(
    observe_project, user, eval_template, monkeypatch
):
    early = _fill(observe_project, user, eval_template, 1)
    late = {}

    def store_meanwhile(_hook, **_kwargs):
        # The request has read the time and not yet marked every table.
        late.update(_fill(observe_project, user, eval_template, 1))

    monkeypatch.setattr(
        "tracer.services.attachments.retention.run_deletion_hook", store_meanwhile
    )
    _delete(observe_project)
    assert _live(early) == _each(0)
    assert _live(late) == _each(1)

    project_retirement.run_due(BUDGET)
    assert _live(late) == _each(1)


@pytest.mark.unit
@pytest.mark.django_db
def test_the_request_keeps_a_row_that_changed_hands_after_it_was_chosen(
    observe_project, other_project, user, eval_template, monkeypatch
):
    stored = _fill(observe_project, user, eval_template, 2)
    first_ids = project_deletion._first_ids
    given_away = {}

    def choose_then_give_one_away(rows, limit=None):
        ids = first_ids(rows, limit)
        model = rows.model
        if ids and model is not EvalLogger:
            given_away[model] = ids[0]
            column = "tracer_project_id" if model is Score else "project_id"
            model.no_workspace_objects.filter(pk=ids[0]).update(
                **{column: other_project.pk}
            )
        return ids

    monkeypatch.setattr(project_deletion, "_first_ids", choose_then_give_one_away)
    _delete(observe_project)

    assert set(given_away) == {Trace, ObservationSpan, TraceSession, Score}
    for model, pk in given_away.items():
        live = model._base_manager.filter(pk__in=stored[model], deleted=False)
        assert list(live.values_list("pk", flat=True)) == [pk]


@pytest.mark.unit
@pytest.mark.django_db
def test_a_large_project_is_worked_off_in_batches_and_nothing_else_is_touched(
    observe_project,
    other_project,
    other_organization_project,
    user,
    eval_template,
    monkeypatch,
):
    monkeypatch.setattr(project_retirement, "INLINE_ROWS", 2)
    monkeypatch.setattr(project_retirement, "_BATCH", 3)
    elsewhere, other_user = other_organization_project
    stored = _fill(observe_project, user, eval_template, 10)
    neighbours = _fill(other_project, user, eval_template, 2)
    others = _fill(elsewhere, other_user, eval_template, 2)

    _delete(observe_project)
    assert _live(stored) == _each(8)

    with CaptureQueriesContext(connection) as captured:
        counts = project_retirement.run_due(BUDGET)

    assert counts["rows"] == 8 * len(STORED)
    assert _live(stored) == _each(0)
    assert _live(neighbours) == _each(2)
    assert _live(others) == _each(2)
    table = connection.ops.quote_name(Trace._meta.db_table)
    updates = [
        query["sql"]
        for query in captured.captured_queries
        if query["sql"].startswith(f"UPDATE {table} SET")
    ]
    # Eight rows: three, three and two.
    assert len(updates) == 3


@pytest.mark.unit
@pytest.mark.django_db
def test_a_project_finishes_after_a_pass_that_finds_nothing(
    observe_project, user, eval_template, monkeypatch
):
    monkeypatch.setattr(project_retirement, "INLINE_ROWS", 1)
    _fill(observe_project, user, eval_template, 3)
    _delete(observe_project)

    first = project_retirement.run_due(BUDGET)

    job = _job(observe_project)
    assert first["rows"] and not first["finished"]
    assert job.finished_at is None and job.due_at > timezone.now()
    # Not due yet, so nothing takes it.
    assert project_retirement.run_due(BUDGET)["projects"] == 0

    _an_hour_later(observe_project)
    second = project_retirement.run_due(BUDGET)
    assert (second["rows"], second["finished"]) == (0, 1)


@pytest.mark.unit
@pytest.mark.django_db
def test_a_second_run_over_a_finished_project_changes_nothing(
    observe_project, user, eval_template, no_wait
):
    stored = _fill(observe_project, user, eval_template, 2)
    _delete(observe_project)
    project_retirement.run_due(BUDGET)

    def states():
        return {
            model: sorted(
                model._base_manager.filter(pk__in=ids).values_list(
                    "pk", "deleted", "deleted_at", "updated_at"
                )
            )
            for model, ids in stored.items()
        }

    before = states()
    ProjectRetirement.objects.update(finished_at=None, due_at=timezone.now())

    counts = project_retirement.run_due(BUDGET)

    assert (counts["rows"], counts["finished"]) == (0, 1)
    assert states() == before


@pytest.mark.unit
@pytest.mark.django_db
def test_a_run_stops_at_its_budget_and_the_next_one_goes_on(
    observe_project, user, eval_template, monkeypatch, clock
):
    monkeypatch.setattr(project_retirement, "INLINE_ROWS", 0)
    monkeypatch.setattr(project_retirement, "_BATCH", 1)
    stored = _fill(observe_project, user, eval_template, 3)
    _delete(observe_project)
    # A batch takes one second here.
    monkeypatch.setattr(
        project_retirement._Run,
        "pause",
        lambda _run: setattr(clock, "now", clock.now + 1),
    )

    assert project_retirement.run_due(2)["rows"] == 2
    job = _job(observe_project)
    assert job.finished_at is None and job.attempts == 0
    assert job.due_at <= timezone.now()
    # Scores come first.
    assert _live(stored) == {**_each(3), Score: 1}

    assert project_retirement.run_due(1000)["rows"] == 3 * len(STORED) - 2
    assert _live(stored) == _each(0)


@pytest.mark.unit
@pytest.mark.django_db
def test_work_lost_with_its_worker_is_taken_again(
    observe_project, user, eval_template, monkeypatch
):
    monkeypatch.setattr(project_retirement, "INLINE_ROWS", 0)
    stored = _fill(observe_project, user, eval_template, 2)
    _delete(observe_project)

    # A worker takes the project and is never heard of again.
    taken = project_retirement._take()
    assert taken is not None and taken.pk == observe_project.pk
    assert project_retirement.run_due(BUDGET)["projects"] == 0
    assert _live(stored) == _each(2)

    # The lease has ended.
    _make_due(observe_project)
    assert project_retirement.run_due(BUDGET)["projects"] == 1
    assert _live(stored) == _each(0)


@pytest.mark.unit
@pytest.mark.django_db
def test_a_worker_that_lost_its_lease_does_not_overwrite_the_next_one(
    observe_project,
):
    _delete(observe_project)
    late = project_retirement._take()
    _make_due(observe_project)
    current = project_retirement._take()
    assert late is not None and current is not None

    assert not project_retirement._settle(late, finished_at=timezone.now())
    assert _job(observe_project).finished_at is None

    assert project_retirement._settle(current, finished_at=timezone.now())
    assert _job(observe_project).finished_at is not None


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("change", ["restore", "takeover"])
def test_rows_chosen_before_the_project_changed_hands_are_not_marked(
    observe_project, user, eval_template, monkeypatch, change
):
    monkeypatch.setattr(project_retirement, "INLINE_ROWS", 0)
    stored = _fill(observe_project, user, eval_template, 2)
    _delete(observe_project)
    held = project_retirement._Run.held
    others: list[Any] = []

    def change_hands():
        if change == "restore":
            _restore(observe_project)
            return None
        past = timezone.now() - timedelta(seconds=1)
        ProjectRetirement.objects.update(due_at=past)
        return project_retirement._take()

    def held_after_the_change(run):
        # The rows are read and nothing is held yet.
        if not others:
            others.append(_elsewhere(change_hands))
        return held(run)

    monkeypatch.setattr(project_retirement._Run, "held", held_after_the_change)

    counts = project_retirement.run_due(BUDGET)

    assert (counts["rows"], counts["finished"], counts["failed"]) == (0, 0, 0)
    assert _live(stored) == _each(2)
    if change == "takeover":
        # The other run's hold on the work is as it took it.
        [other] = others
        assert other is not None
        job = _job(observe_project)
        assert (job.due_at, job.progress) == (other.due_at, {})


@pytest.mark.django_db(transaction=True)
def test_a_restore_waits_for_the_clickhouse_write_in_flight(
    observe_project, monkeypatch, clickhouse
):
    clickhouse.spans[date(2026, 12, 28)] = [_span(1), _span(2)]
    monkeypatch.setattr(project_tombstones, "PAGE_ROWS", 1)
    _delete(observe_project)
    pid: list[int] = []
    ready, restores = Event(), []

    with ThreadPoolExecutor(max_workers=1) as pool:

        def write(rows):
            clickhouse.written.extend(rows)
            restores.append(
                pool.submit(worker, lambda: _restore(observe_project), ready, pid)
            )
            assert ready.wait(5)
            assert Project._meta.db_table in blocked_query(pid[0])

        def wait_for_the_restore(_run):
            for restore in restores:
                restore.result(timeout=10)

        monkeypatch.setattr(project_tombstones, "write_spans", write)
        monkeypatch.setattr(project_retirement._Run, "pause", wait_for_the_restore)
        counts = project_retirement.run_due(BUDGET)

    # The second page was listed before the restore and is not written.
    assert clickhouse.written == [_span(1)]
    assert (counts["rows"], counts["finished"]) == (1, 0)
    observe_project.refresh_from_db()
    assert observe_project.deleted is False


@pytest.mark.django_db(transaction=True)
def test_no_run_takes_work_that_is_being_written_for(
    observe_project, monkeypatch, clickhouse
):
    clickhouse.spans[date(2026, 12, 28)] = [_span(1)]
    _delete(observe_project)
    taken = []

    def write(rows):
        clickhouse.written.extend(rows)
        # The lease has long ended for the other run.
        later = timezone.now() + timedelta(hours=1)
        with monkeypatch.context() as patched:
            patched.setattr(
                project_retirement, "timezone", SimpleNamespace(now=lambda: later)
            )
            taken.append(_elsewhere(project_retirement._take))

    monkeypatch.setattr(project_tombstones, "write_spans", write)

    assert project_retirement.run_due(BUDGET)["rows"] == 1
    assert taken == [None]


@pytest.mark.unit
@pytest.mark.django_db
def test_what_was_stored_after_the_deletion_is_left_alone(
    observe_project, user, eval_template
):
    _delete(observe_project)
    later = _fill(observe_project, user, eval_template, 1)

    assert project_retirement.run_due(BUDGET)["rows"] == 0

    assert _live(later) == _each(1)


@pytest.mark.unit
@pytest.mark.django_db
def test_a_restored_project_keeps_what_is_left(
    observe_project, user, eval_template, monkeypatch
):
    monkeypatch.setattr(project_retirement, "INLINE_ROWS", 1)
    stored = _fill(observe_project, user, eval_template, 3)
    _delete(observe_project)
    _restore(observe_project)

    counts = project_retirement.run_due(BUDGET)

    assert (counts["rows"], counts["finished"]) == (0, 1)
    assert _live(stored) == _each(2)

    # Deleted again, it starts over with the new time.
    _delete(observe_project)
    assert _job(observe_project).finished_at is None
    project_retirement.run_due(BUDGET)
    assert _live(stored) == _each(0)


@pytest.mark.unit
@pytest.mark.django_db
def test_a_project_deleted_again_another_way_starts_over_with_that_time(
    observe_project, user, eval_template
):
    _delete(observe_project)
    _restore(observe_project)
    later = _fill(observe_project, user, eval_template, 1)
    again = timezone.now()
    Project._base_manager.filter(pk=observe_project.pk).update(
        deleted=True, deleted_at=again
    )

    project_retirement.run_due(BUDGET)

    assert _job(observe_project).cutoff == again
    assert _live(later) == _each(0)


# ---------------------------------------------------------------------------
# Whose evaluations and scores
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.django_db
@pytest.mark.parametrize("inline_rows", [2_000, 0])
def test_evaluations_are_found_by_a_deleted_config_and_by_the_task(
    observe_project, other_project, user, eval_template, monkeypatch, inline_rows
):
    monkeypatch.setattr(project_retirement, "INLINE_ROWS", inline_rows)
    stored = _fill(observe_project, user, eval_template, 1)
    kept = _fill(other_project, user, eval_template, 1)
    # Deleted before the project was.
    CustomEvalConfig.no_workspace_objects.filter(project=observe_project).update(
        deleted=True
    )
    task = EvalTask.no_workspace_objects.create(
        project=observe_project, name="Task", filters={}
    )
    span = ObservationSpan.no_workspace_objects.get(pk=stored[ObservationSpan][0])
    [of_task] = EvalLogger.no_workspace_objects.bulk_create(
        [
            EvalLogger(
                trace_id=span.trace_id,
                observation_span=span,
                eval_task_id=str(task.pk),
                output_float=0.5,
            )
        ]
    )
    stored[EvalLogger].append(of_task.pk)
    _delete(observe_project)
    assert _live(stored)[EvalLogger] == (0 if inline_rows else 2)

    project_retirement.run_due(BUDGET)

    assert _live(stored) == _each(0)
    assert _live(kept) == _each(1)


@pytest.mark.unit
@pytest.mark.django_db
def test_a_search_by_config_that_took_the_whole_budget_is_not_repeated(
    observe_project, clock, monkeypatch
):
    monkeypatch.setattr(project_retirement, "INLINE_ROWS", 0)
    task = EvalTask.no_workspace_objects.create(
        project=observe_project, name="Task", filters={}
    )
    trace = Trace.no_workspace_objects.create(project=observe_project, name="trace")
    span = ObservationSpan.no_workspace_objects.create(
        id="our-span",
        project=observe_project,
        trace=trace,
        name="root",
        observation_type="llm",
        start_time=timezone.now(),
    )
    [of_task] = EvalLogger.no_workspace_objects.bulk_create(
        [
            EvalLogger(
                trace=trace,
                observation_span=span,
                eval_task_id=str(task.pk),
                output_float=0.5,
            )
        ]
    )
    _delete(observe_project)
    results = connection.ops.quote_name(EvalLogger._meta.db_table)
    configs = connection.ops.quote_name(CustomEvalConfig._meta.db_table)
    searches: list[str] = []

    def slow_search(execute, sql, params, many, context):
        answer = execute(sql, params, many, context)
        if f"FROM {results}" in sql and f"JOIN {configs}" in sql:
            searches.append(sql)
            clock.now += 41
        return answer

    with connection.execute_wrapper(slow_search):
        # The search finds nothing, and then the time is up.
        assert project_retirement.run_due(40)["rows"] == 0
        assert _deleted(of_task) is False

        # The next run goes on with what comes after it: the result of the
        # task, the span and the trace.
        assert project_retirement.run_due(40)["rows"] == 3

    assert len(searches) == 1
    assert [_deleted(row) for row in (of_task, span, trace)] == [True] * 3


def _import(project, span_id):
    """One trace with one score, as an import stores them. Every project gets
    the same trace and score ids from the sender."""
    upsert_langfuse_trace(
        assembled_trace={
            "id": "shared-trace",
            "observations": [
                {
                    "id": span_id,
                    "type": "SPAN",
                    "name": "answer",
                    "startTime": "2026-05-01T00:00:00.000Z",
                    "endTime": "2026-05-01T00:00:01.000Z",
                }
            ],
            "scores": [
                {
                    "id": "shared-score",
                    "observationId": span_id,
                    "name": "quality",
                    "value": 0.5,
                }
            ],
        },
        transformer=LangfuseTransformer(),
        project_id=str(project.id),
        org=project.organization,
        workspace=project.workspace,
        org_id=project.organization_id,
    )
    stored = EvalLogger.no_workspace_objects.get(
        eval_id="shared-score", trace__project_id=project.id
    )
    assert stored.custom_eval_config_id is None and not stored.eval_task_id
    return stored


def _landing_tables(*names):
    """A ClickHouse double with these copies of the migrated tables."""

    def query(sql, parameters):
        with connection.cursor() as cursor:
            cursor.execute(sql, parameters)
            return cursor.fetchall()

    inventory = oss_cdc_source.inspect_source(
        query,
        source=PeerTarget(
            "pg_source", "postgres", 5432, connection.settings_dict["NAME"]
        ),
        tables=oss_cdc_bootstrap.landing_tables(include_usage_schema=False),
    )
    definitions = oss_cdc_bootstrap._source_definitions(
        inventory, include_usage_schema=False
    )
    client = FakeClickHouse()
    for name in names:
        client._install_source_table(name, definitions[name])
    return client


def _copy(client, table, ids):
    """Copy rows as change capture does; the newest copy of each."""
    connection.ensure_connection()
    specs, errors = oss_outbox_cdc.load_specs(connection.connection, client, [table])
    assert errors == {}
    newest = max((row["_peerdb_version"] for row in client.rows[table]), default=0)
    oss_outbox_cdc.apply_keys(
        connection.connection,
        client,
        specs[table],
        ids,
        oss_outbox_cdc.VersionClock(newest),
        Counter(),
    )
    return client.live(table)


@pytest.mark.integration
@pytest.mark.django_db
@pytest.mark.parametrize("inline_rows", [2_000, 0])
def test_an_imported_score_goes_in_postgres_and_in_its_clickhouse_copy(
    observe_project, other_project, monkeypatch, inline_rows
):
    monkeypatch.setattr(project_retirement, "INLINE_ROWS", inline_rows)
    ours = _import(observe_project, "our-span")
    theirs = _import(other_project, "their-span")
    both = [ours.pk, theirs.pk]
    copies = _landing_tables("tracer_eval_logger")
    before = _copy(copies, "tracer_eval_logger", both)
    assert {pk: bool(row["deleted"]) for pk, row in before.items()} == {
        ours.pk: False,
        theirs.pk: False,
    }

    _delete(observe_project)
    project_retirement.run_due(BUDGET)

    assert _deleted(ours) is True
    assert _deleted(theirs) is False
    # The row still exists in Postgres, so its copy is not a removed one: it
    # is deleted by the application's own flag.
    after = _copy(copies, "tracer_eval_logger", both)
    assert {pk: bool(row["deleted"]) for pk, row in after.items()} == {
        ours.pk: True,
        theirs.pk: False,
    }
    assert after[ours.pk]["_peerdb_is_deleted"] == 0
    assert after[ours.pk]["_peerdb_version"] > before[ours.pk]["_peerdb_version"]


@pytest.mark.unit
@pytest.mark.django_db
def test_a_result_on_a_span_of_another_project_is_kept_and_reported(
    observe_project, other_project, no_wait
):
    ours = _import(observe_project, "our-span")
    theirs = _import(other_project, "their-span")
    [mixed] = EvalLogger.no_workspace_objects.bulk_create(
        [
            EvalLogger(
                trace_id=ours.trace_id,
                observation_span_id=theirs.observation_span_id,
                output_float=0.5,
            )
        ]
    )

    _delete(observe_project)
    counts = project_retirement.run_due(BUDGET)

    assert (_deleted(ours), _deleted(mixed)) == (True, False)
    job = _job(observe_project)
    assert job.unresolved == ["trace_evaluations"]
    assert counts["finished"] == 0 and job.finished_at is None


@pytest.mark.unit
@pytest.mark.django_db
def test_results_of_whole_sessions_go_with_the_projects_own_sessions(
    observe_project, other_project
):
    ours, theirs = TraceSession.no_workspace_objects.bulk_create(
        [TraceSession(project=observe_project), TraceSession(project=other_project)]
    )
    of_ours, of_theirs = EvalLogger.no_workspace_objects.bulk_create(
        [
            EvalLogger(trace_session=session, target_type="session", output_float=0.5)
            for session in (ours, theirs)
        ]
    )

    _delete(observe_project)
    project_retirement.run_due(BUDGET)

    assert (_deleted(of_ours), _deleted(of_theirs)) == (True, False)


@pytest.mark.unit
@pytest.mark.django_db
def test_a_score_without_a_project_goes_only_with_the_projects_own_trace(
    observe_project, other_organization_project, user
):
    elsewhere, other_user = other_organization_project
    trace = Trace.no_workspace_objects.create(project=observe_project, name="scored")
    label = _label(observe_project, names_project=False)
    other_label = _label(elsewhere)
    on_own_trace = _score(observe_project, user, label, trace.id, names_project=False)
    on_unknown_trace = _score(
        observe_project, user, label, uuid.uuid4(), names_project=False
    )
    of_other_organization = _score(
        elsewhere, other_user, other_label, trace.id, names_project=False
    )
    Score.no_workspace_objects.bulk_create(
        [on_own_trace, on_unknown_trace, of_other_organization]
    )
    _delete(observe_project)

    project_retirement.run_due(BUDGET)

    assert _deleted(on_own_trace) is True
    assert _deleted(on_unknown_trace) is False
    assert _deleted(of_other_organization) is False
    # Nothing says that either of them may be the project's.
    assert _job(observe_project).unresolved == []


@pytest.fixture
def score_on_a_shared_span_id(observe_project, other_project, user):
    """A score of the neighbour on a span that only ClickHouse has, and whose
    id the project uses too, for a span Postgres has."""
    trace = Trace.no_workspace_objects.create(project=observe_project, name="ours")
    ObservationSpan.no_workspace_objects.create(
        id="shared-span",
        project=observe_project,
        trace=trace,
        name="root",
        observation_type="llm",
        start_time=timezone.now(),
    )
    score = _score(
        other_project,
        user,
        _label(other_project),
        uuid.uuid4(),
        names_project=False,
        span_id="shared-span",
    )
    score.save()
    return score


@pytest.mark.unit
@pytest.mark.django_db
@pytest.mark.parametrize("resolved_to", ["the deleted project", "another project"])
def test_a_score_two_projects_may_own_is_kept_and_reported(
    observe_project, score_on_a_shared_span_id, no_wait, resolved_to
):
    _delete(observe_project)
    counts = project_retirement.run_due(BUDGET)

    # Postgres knows the span from this project and the trace from nowhere.
    assert _deleted(score_on_a_shared_span_id) is False
    job = _job(observe_project)
    assert job.unresolved == ["unstamped_scores"]
    assert counts["finished"] == 0 and job.finished_at is None
    # Only scores are looked at again, and not soon.
    assert job.due_at > timezone.now() + timedelta(hours=23)
    assert set(job.progress["done"]) == set(project_retirement._STEPS) - {
        "scores",
        "unstamped_scores",
    }

    # Once the score says whose it is, the work ends.
    ours = resolved_to == "the deleted project"
    Score.no_workspace_objects.filter(pk=score_on_a_shared_span_id.pk).update(
        tracer_project_id=observe_project.pk if ours else uuid.uuid4()
    )
    _make_due(observe_project)
    counts = project_retirement.run_due(BUDGET)
    assert _deleted(score_on_a_shared_span_id) is ours
    # Two passes: one over the scores, and a whole one that finds nothing.
    assert (counts["projects"], counts["rows"]) == (2, int(ours))
    assert counts["finished"] == 1
    assert _job(observe_project).unresolved == []


@pytest.mark.unit
@pytest.mark.django_db
def test_a_pass_over_some_steps_does_not_finish_the_work(
    observe_project, score_on_a_shared_span_id, no_wait
):
    _delete(observe_project)
    project_retirement.run_due(BUDGET)
    assert _job(observe_project).progress["partial"] is True

    # What arrived meanwhile belongs to a step that is not looked at again.
    arrived = Trace.no_workspace_objects.create(project=observe_project, name="late")
    Trace.no_workspace_objects.filter(pk=arrived.pk).update(
        created_at=_job(observe_project).cutoff - timedelta(seconds=1)
    )
    Score.no_workspace_objects.filter(pk=score_on_a_shared_span_id.pk).update(
        tracer_project_id=uuid.uuid4()
    )
    _make_due(observe_project)

    assert project_retirement.run_due(BUDGET)["finished"] == 1
    assert _deleted(arrived) is True


@pytest.mark.unit
@pytest.mark.django_db
@pytest.mark.parametrize("given_to", ["the deleted project", "another project"])
def test_a_score_that_gets_its_project_between_the_two_score_steps(
    observe_project, other_project, user, no_wait, monkeypatch, given_to
):
    ours = given_to == "the deleted project"
    owner = observe_project if ours else other_project
    label = _label(observe_project, names_project=False)
    score = _score(observe_project, user, label, uuid.uuid4(), names_project=False)
    score.save()
    look = project_retirement._STEPS["unstamped_scores"]

    def look_after_the_change(run):
        # The scores that name the project have been looked for already.
        Score.no_workspace_objects.filter(
            pk=score.pk, tracer_project_id__isnull=True
        ).update(tracer_project_id=owner.pk)
        look(run)

    monkeypatch.setitem(
        project_retirement._STEPS, "unstamped_scores", look_after_the_change
    )
    _delete(observe_project)

    counts = project_retirement.run_due(BUDGET)

    assert _deleted(score) is ours
    # Seen at the end of the first pass, marked in the second, and a third one
    # finds nothing. What another project got needs none of that.
    assert (counts["projects"], counts["rows"]) == ((3, 1) if ours else (1, 0))
    assert counts["finished"] == 1


@pytest.mark.unit
@pytest.mark.django_db
def test_a_score_that_gets_its_project_is_marked_while_another_row_stays_unclear(
    observe_project, other_project, user, no_wait
):
    ours = _import(observe_project, "our-span")
    theirs = _import(other_project, "their-span")
    EvalLogger.no_workspace_objects.bulk_create(
        [
            EvalLogger(
                trace_id=ours.trace_id,
                observation_span_id=theirs.observation_span_id,
                output_float=0.5,
            )
        ]
    )
    label = _label(observe_project, names_project=False)
    score = _score(observe_project, user, label, uuid.uuid4(), names_project=False)
    score.save()
    _delete(observe_project)
    project_retirement.run_due(BUDGET)
    # From now on only this step is gone through, and not the scores.
    assert _job(observe_project).unresolved == ["trace_evaluations"]
    assert _deleted(score) is False

    Score.no_workspace_objects.filter(pk=score.pk).update(
        tracer_project_id=observe_project.pk
    )
    _make_due(observe_project)
    counts = project_retirement.run_due(BUDGET)

    assert _deleted(score) is True
    assert (counts["rows"], counts["finished"]) == (1, 0)
    job = _job(observe_project)
    assert job.unresolved == ["trace_evaluations"]
    assert job.due_at > timezone.now() + timedelta(hours=23)


def _span_score(project, user, *, linked):
    """A legacy score and a retained item. Neither store has the span."""
    org, workspace = project.organization, project.workspace
    label = _make_text_label(org, workspace)
    span_id = f"span_{uuid.uuid4().hex[:16]}"
    queue, item = _make_span_queue_item(
        org,
        workspace,
        user,
        project,
        SimpleNamespace(id=span_id),
        label,
        source_preview={"type": "observation_span", "trace_id": str(uuid.uuid4())},
    )
    score = Score.no_workspace_objects.create(
        organization=org,
        workspace=workspace,
        source_type="observation_span",
        observation_span_id=span_id,
        label=label,
        annotator=user,
        value={"text": "original"},
        score_source="human",
        queue_item=item if linked else None,
    )
    return queue, item, score


def _store_span(project, span_id):
    trace = Trace.no_workspace_objects.create(project=project, name="legacy")
    return ObservationSpan.no_workspace_objects.create(
        id=span_id, trace=trace, project=project, observation_type="llm", name="root"
    )


def _finish_deletion(project):
    _delete(project)
    counts = project_retirement.run_due(BUDGET)
    assert not counts["failed"] and counts["finished"] == 1
    job = _job(project)
    assert job.finished_at is not None and not job.unresolved


def _check_original(score, *, retired):
    rows = Score._base_manager.filter(observation_span_id=score.observation_span_id)
    saved = rows.get()
    assert saved.pk == score.pk and saved.created_at == score.created_at
    assert saved.deleted is retired
    assert saved.tracer_project_id is None and saved.trace_id is None
    assert saved.queue_item_id == score.queue_item_id
    assert saved.value == score.value and saved.value_history == score.value_history
    if not retired:
        assert saved.updated_at == score.updated_at


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("action", ["import", "submit"])
@pytest.mark.parametrize("linked", [False, True])
def test_queue_write_cannot_give_an_old_score_to_a_finished_project(
    observe_project, user, auth_client, no_wait, monkeypatch, action, linked
):
    from model_hub.views import annotation_queues

    project = observe_project
    queue, item, score = _span_score(project, user, linked=linked)
    if not linked:
        # A default queue attaches an existing answer before the upsert.
        queue.is_default = True
        queue.save(update_fields=["is_default"])
    checked: list[bool] = []
    if action == "submit":
        check = annotation_queues._queue_item_source_project_ids

        def check_then_delete(*args, **kwargs):
            allowed = check(*args, **kwargs)
            if allowed and not checked:
                checked.append(True)
                _elsewhere(lambda: _finish_deletion(project))
            return allowed

        monkeypatch.setattr(
            annotation_queues, "_queue_item_source_project_ids", check_then_delete
        )
        monkeypatch.setattr(
            annotation_queues, "_span_notes_target_for_queue_item", lambda item: None
        )
    else:
        _finish_deletion(project)

    response = auth_client.post(
        f"/model-hub/annotation-queues/{queue.pk}/items/{item.pk}/"
        f"annotations/{action}/",
        {"annotations": [{"label_id": str(score.label_id), "value": "edited"}]},
        format="json",
    )

    assert bool(checked) == (action == "submit")
    assert response.status_code == 400, response.data
    assert "project is no longer available" in str(response.data)
    job = _job(project)
    assert score.created_at <= job.cutoff and job.finished_at is not None
    assert not project_retirement._stamped_scores(job).exists()
    _check_original(score, retired=linked)
    assert project_retirement.run_due(BUDGET)["projects"] == 0


@pytest.mark.django_db
@pytest.mark.parametrize("source", ["trace", "item"])
@pytest.mark.parametrize("arrival", ["late", "retained", "known", "live", "missing"])
def test_legacy_backfill_rechecks_the_project_before_upsert(
    observe_project, user, no_wait, monkeypatch, source, arrival
):
    project = observe_project
    _, item, score = _span_score(project, user, linked=arrival == "retained")
    if source == "item":
        ItemAnnotation.objects.create(
            queue_item=item,
            label=score.label,
            annotator=user,
            organization=project.organization,
            value={"text": "legacy"},
        )
    if arrival in ("late", "retained"):
        # Only the attached score has an owner before the span arrives.
        _finish_deletion(project)
        _check_original(score, retired=arrival == "retained")
    span = _store_span(project, score.observation_span_id)
    if source == "trace":
        TraceAnnotation.objects.create(
            observation_span=span,
            annotation_label=score.label,
            user=user,
            annotation_value="legacy",
        )
    if arrival == "known":
        _finish_deletion(project)
        _check_original(score, retired=True)

    if arrival == "missing":
        missing = uuid.uuid4()
        if source == "item":
            QueueItem._base_manager.filter(pk=item.pk).update(project_id=missing)
        else:
            monkeypatch.setattr(
                "model_hub.utils.annotation_queue_helpers.tracer_project_id_for_source",
                lambda *args: missing,
            )

    output = StringIO()
    call_command("backfill_scores", source=source, stdout=output)

    if arrival == "live":
        assert "skipped_deleted_project=0" in output.getvalue()
        score.refresh_from_db()
        assert score.tracer_project_id == project.pk and score.trace_id == span.trace_id
        assert score.value == {"text": "legacy"}
    else:
        assert "0 created, 1 skipped (skipped_deleted_project=1)" in output.getvalue()
        _check_original(score, retired=arrival in ("known", "retained"))
        if arrival != "missing":
            assert score.created_at <= _job(project).cutoff
            assert not project_retirement._stamped_scores(_job(project)).exists()
            assert project_retirement.run_due(BUDGET)["projects"] == 0


@pytest.mark.django_db
@pytest.mark.parametrize(
    "conflict",
    [
        None,
        "label",
        "wrong item",
        "foreign item",
        "foreign span",
        "other pin",
        "other owner",
        "two owners",
        "disputed",
    ],
)
def test_retained_item_identifies_an_expired_span_unless_evidence_conflicts(
    observe_project,
    other_project,
    other_organization_project,
    user,
    no_wait,
    clickhouse,
    conflict,
):
    project = observe_project
    foreign, _ = other_organization_project
    _, item, score = _span_score(project, user, linked=True)
    span_id = score.observation_span_id
    ours = ("spans", "id", span_id, str(project.pk), False)
    theirs = ("spans", "id", span_id, str(other_project.pk), False)
    if conflict == "label":
        AnnotationsLabels._base_manager.filter(pk=score.label_id).update(
            project=other_project
        )
    elif conflict == "wrong item":
        QueueItem._base_manager.filter(pk=item.pk).update(observation_span_id="other")
    elif conflict == "foreign item":
        QueueItem._base_manager.filter(pk=item.pk).update(
            organization=foreign.organization
        )
    elif conflict == "foreign span":
        _store_span(foreign, span_id)
    elif conflict == "other pin":
        QueueItem._base_manager.filter(pk=item.pk).update(project=other_project)
        clickhouse.owners.add(ours)
    elif conflict == "other owner":
        clickhouse.owners.add(theirs)
    elif conflict == "two owners":
        clickhouse.owners.update({ours, theirs})
    elif conflict == "disputed":
        clickhouse.owners.add(("spans", "id", span_id, str(project.pk), True))

    _delete(project)
    counts = project_retirement.run_due(BUDGET)

    assert counts["failed"] == 0
    _check_original(score, retired=conflict is None)
    job = _job(project)
    assert job.unresolved == ([] if conflict is None else ["unstamped_scores"])
    assert (job.finished_at is not None) == (conflict is None)


@pytest.mark.django_db
def test_queue_evidence_keeps_sibling_and_post_cutoff_scores(
    observe_project, other_project, user, no_wait
):
    _, _, sibling = _span_score(other_project, user, linked=True)
    _, _, later = _span_score(observe_project, user, linked=True)
    _delete(observe_project)
    job = _job(observe_project)
    Score._base_manager.filter(pk=later.pk).update(
        created_at=job.cutoff + timedelta(seconds=1)
    )
    later.refresh_from_db()
    assert project_retirement.run_due(BUDGET)["finished"] == 1
    for score in (sibling, later):
        _check_original(score, retired=False)


def _annotation_record(span_id, label_id):
    return {
        "observation_span_id": span_id,
        "annotations": [{"annotation_label_id": str(label_id), "value": "updated"}],
    }


@pytest.mark.django_db
@pytest.mark.parametrize("writer", ["single", "bulk", "span", "bulk spans"])
def test_prefetched_span_cannot_stamp_a_score_after_cleanup(
    observe_project, user, auth_client, no_wait, monkeypatch, writer
):
    from model_hub.views import scores
    from tracer.views import observation_span

    project = observe_project
    _, _, score = _span_score(project, user, linked=False)
    _finish_deletion(project)
    span = _store_span(project, score.observation_span_id)
    # A late source, or the same object prefetched while the project was live.
    monkeypatch.setattr(scores, "resolve_source_object", lambda *a, **kw: span)
    monkeypatch.setattr(
        observation_span, "_resolve_span_to_annotate", lambda *a, **kw: span
    )
    label_id = str(score.label_id)
    payload: dict[str, Any]
    if writer == "bulk spans":
        path = "/tracer/bulk-annotation/"
        payload = {"records": [_annotation_record(span.pk, label_id)]}
    elif writer == "span":
        path = "/tracer/observation-span/add_annotations/"
        payload = {
            "observation_span_id": span.pk,
            "annotation_values": {label_id: "updated"},
        }
    else:
        path = "/model-hub/scores/"
        payload = {"source_type": "observation_span", "source_id": span.pk}
        answer = {"label_id": label_id, "value": {"text": "updated"}}
        if writer == "bulk":
            path += "bulk/"
            payload["scores"] = [answer]
        else:
            payload.update(answer)

    response = auth_client.post(path, payload, format="json")

    assert response.status_code == 400, response.data
    assert "project is no longer available" in str(response.data)
    _check_original(score, retired=False)
    assert not project_retirement._stamped_scores(_job(project)).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("reverse", [False, True])
def test_bulk_annotations_lock_all_projects_in_id_order_before_items(
    observe_project, other_project, user, auth_client, settings, reverse
):
    projects = sorted([observe_project, other_project], key=lambda p: p.pk)
    records: list[dict[str, Any]] = []
    expected: dict[str, Any] = {}
    if reverse:
        projects.reverse()
    for project in projects:
        _, _, score = _span_score(project, user, linked=False)
        _store_span(project, score.observation_span_id)
        records.append(_annotation_record(score.observation_span_id, score.label_id))
        expected[score.observation_span_id] = project.pk

    settings.FI_SESSIONS_PG_REVISIONS_ENABLED = True
    with CaptureQueriesContext(connection) as queries:
        response = auth_client.post(
            "/tracer/bulk-annotation/", {"records": records}, format="json"
        )

    assert response.status_code == 200, response.data
    statements = [q["sql"] for q in queries.captured_queries]
    gate = next(sql for sql in statements if "pg_advisory_xact_lock" in sql)
    assert "hashtextextended" not in gate
    locks = [
        sql for sql in statements if "FOR NO KEY UPDATE" in sql or "FOR UPDATE" in sql
    ]
    project_lock = next(
        sql
        for sql in locks
        if 'FROM "tracer_project"' in sql
        # The driver writes an id without its dashes.
        and all(project.pk.hex in sql for project in projects)
    )
    assert 'ORDER BY "tracer_project"."id" ASC' in project_lock
    assert 'FOR NO KEY UPDATE OF "tracer_project"' in project_lock
    assert '"tracer_project"."deleted"' in project_lock
    item_table = f'FROM "{QueueItem._meta.db_table}"'
    child_lock = next(sql for sql in locks if item_table in sql)
    assert statements.index(gate) < statements.index(project_lock)
    assert locks.index(project_lock) < locks.index(child_lock)
    for span_id, project_id in expected.items():
        saved = Score.no_workspace_objects.get(observation_span_id=span_id)
        assert saved.tracer_project_id == project_id
        assert saved.value == {"text": "updated"}


@pytest.mark.django_db
@pytest.mark.parametrize("scope", ["missing", "organization", "workspace"])
def test_queue_import_rechecks_the_scope_of_the_cached_project(
    observe_project, other_organization_project, user, auth_client, scope
):
    queue, item, score = _span_score(observe_project, user, linked=True)
    foreign, _ = other_organization_project
    if scope == "workspace":
        elsewhere = Workspace.objects.create(
            name="Moved", organization=observe_project.organization
        )
        Project._base_manager.filter(pk=observe_project.pk).update(workspace=elsewhere)
    else:
        project_id = foreign.pk if scope == "organization" else uuid.uuid4()
        QueueItem._base_manager.filter(pk=item.pk).update(project_id=project_id)

    response = auth_client.post(
        f"/model-hub/annotation-queues/{queue.pk}/items/{item.pk}/annotations/import/",
        {"annotations": [{"label_id": str(score.label_id), "value": "changed"}]},
        format="json",
    )

    assert response.status_code == 400, response.data
    assert "project is no longer available" in str(response.data)
    _check_original(score, retired=False)


@pytest.mark.django_db
@pytest.mark.parametrize("action", ["import", "submit"])
@pytest.mark.parametrize("kind", ["span", "trace", "trace_session"])
def test_an_item_without_a_known_project_still_takes_answers(
    observe_project, user, auth_client, action, kind
):
    """Items from before items recorded a project can have none, and nothing
    says that their project is deleted."""
    queue, item, score = _span_score(observe_project, user, linked=True)
    Score._base_manager.filter(pk=score.pk).delete()
    source: dict[str, Any] = {"project_id": None}
    if kind != "span":
        source |= {"source_type": kind, "observation_span_id": None}
        source[f"{kind}_id"] = uuid.uuid4()
    QueueItem._base_manager.filter(pk=item.pk).update(**source)

    response = auth_client.post(
        f"/model-hub/annotation-queues/{queue.pk}/items/{item.pk}/"
        f"annotations/{action}/",
        {"annotations": [{"label_id": str(score.label_id), "value": "answer"}]},
        format="json",
    )

    assert response.status_code == 200, response.data
    saved = Score.no_workspace_objects.get(queue_item=item)
    assert saved.value == "answer" and saved.tracer_project_id is None


@pytest.mark.django_db
def test_a_score_of_a_simulation_project_is_not_refused(
    observe_project, user, auth_client
):
    _, _, score = _span_score(observe_project, user, linked=False)
    span = _store_span(observe_project, score.observation_span_id)
    agent = AgentDefinition.no_workspace_objects.create(
        agent_name="Simulated",
        description="Simulated",
        inbound=True,
        organization=observe_project.organization,
        workspace=observe_project.workspace,
    )
    Project._base_manager.filter(pk=observe_project.pk).update(simulation_agent=agent)

    response = auth_client.post(
        "/tracer/bulk-annotation/",
        {"records": [_annotation_record(span.pk, score.label_id)]},
        format="json",
    )

    assert response.status_code == 200, response.data
    score.refresh_from_db()
    assert score.tracer_project_id == observe_project.pk


@pytest.mark.django_db
@pytest.mark.parametrize("gone", [False, True])
def test_a_label_restore_leaves_the_scores_of_a_deleted_project(
    observe_project, user, no_wait, gone
):
    _, _, score = _span_score(observe_project, user, linked=True)
    # As an old label cascade left them: deleted, without a time.
    Score._base_manager.filter(pk=score.pk).update(
        tracer_project_id=observe_project.pk, deleted=True, deleted_at=None
    )
    AnnotationsLabels._base_manager.filter(pk=score.label_id).update(deleted=True)
    if gone:
        _finish_deletion(observe_project)

    output = StringIO()
    call_command(
        "restore_label_cascade_scores",
        "--apply",
        "--label",
        str(score.label_id),
        stdout=output,
    )

    assert f"restored={0 if gone else 1} " in output.getvalue()
    assert _deleted(score) is gone


@pytest.mark.django_db
def test_label_restore_checks_the_queue_item_project_for_unstamped_scores(
    observe_project, other_project, user, no_wait
):
    _, _, gone = _span_score(observe_project, user, linked=True)
    _, _, live = _span_score(other_project, user, linked=True)
    _, item, unknown = _span_score(other_project, user, linked=True)
    QueueItem._base_manager.filter(pk=item.pk).update(project_id=None)

    # One archived label has scores from all three items.
    score_ids = [gone.pk, live.pk, unknown.pk]
    Score._base_manager.filter(pk__in=score_ids).update(
        label_id=gone.label_id, tracer_project_id=None, deleted=True, deleted_at=None
    )
    AnnotationsLabels._base_manager.filter(pk=gone.label_id).update(deleted=True)
    _finish_deletion(observe_project)

    output = StringIO()
    call_command(
        "restore_label_cascade_scores",
        "--apply",
        "--label",
        str(gone.label_id),
        stdout=output,
    )

    assert "restored=2 excluded_queue_item=0 " in output.getvalue()
    assert _deleted(gone) is True
    assert _deleted(live) is False
    assert _deleted(unknown) is False


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("delete_first", [False, True])
def test_legacy_item_backfill_and_deletion_lock_the_same_project(
    observe_project, user, delete_first
):
    project = observe_project
    _, item, score = _span_score(project, user, linked=False)
    _store_span(project, score.observation_span_id)
    ItemAnnotation.objects.create(
        queue_item=item,
        label=score.label,
        annotator=user,
        organization=project.organization,
        value={"text": "legacy"},
    )
    ready = Event()
    pid: list[int] = []
    output = StringIO()

    def write():
        call_command("backfill_scores", source="item", stdout=output)

    def delete():
        _delete(project)

    first, second = (delete, write) if delete_first else (write, delete)
    with (
        patch("tracer.services.project_deletion.publish_project_invalidation"),
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        with transaction.atomic():
            first()
            waiting = pool.submit(worker, second, ready, pid)
            assert ready.wait(10)
            assert 'FROM "tracer_project"' in blocked_query(pid[0])
        waiting.result(timeout=30)

    if delete_first:
        assert "skipped_deleted_project=1" in output.getvalue()
        _check_original(score, retired=False)
    else:
        score.refresh_from_db()
        assert score.deleted and score.tracer_project_id == project.pk
        assert score.value == {"text": "legacy"}


@pytest.mark.django_db
def test_an_item_reassigned_after_the_owner_read_keeps_the_score_unresolved(
    observe_project, other_project, user, no_wait, monkeypatch
):
    _, item, score = _span_score(observe_project, user, linked=True)
    _delete(observe_project)
    held = project_retirement._Run.held

    def change_before_lock(run):
        QueueItem._base_manager.filter(pk=item.pk).update(project=other_project)
        return held(run)

    monkeypatch.setattr(project_retirement._Run, "held", change_before_lock)
    assert project_retirement.run_due(BUDGET)["rows"] == 0
    _check_original(score, retired=False)
    assert _job(observe_project).unresolved == ["unstamped_scores"]


@pytest.mark.django_db
def test_default_queue_attachment_rechecks_after_the_score_transaction(
    observe_project, user, no_wait
):
    from model_hub.views.scores import _auto_create_queue_items_for_default_queues

    project = observe_project
    queue, _, score = _span_score(project, user, linked=False)
    queue.is_default = True
    queue.save(update_fields=["is_default"])
    _finish_deletion(project)
    span = _store_span(project, score.observation_span_id)

    _auto_create_queue_items_for_default_queues(
        "observation_span",
        span,
        [score.label_id],
        organization=project.organization,
        score_project_id=project.pk,
    )

    _check_original(score, retired=False)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("written", ["before the last look", "after the last look"])
def test_a_score_is_not_given_to_a_project_deleted_since_the_projects_were_listed(
    observe_project, user, no_wait, monkeypatch, written
):
    score = _score_without_a_project(observe_project, user)
    listed, resume = Event(), Event()
    reports: list[dict[str, Any]] = []

    def find_the_trace(_project_id, *, trace_ids, span_ids):
        # The command has its list of projects, and this one is live in it.
        listed.set()
        assert resume.wait(30)
        return {("trace", str(score.trace_id))}

    monkeypatch.setattr(
        backfill_score_tracer_project, "_read_project_matches", find_the_trace
    )

    def backfill():
        return backfill_score_tracer_project.backfill_tracer_project_ids(
            only_project=str(observe_project.pk)
        )

    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(worker, backfill, Event(), [])

        def finish_the_backfill():
            resume.set()
            reports.append(running.result(timeout=30))

        def look(_job, exists):
            if written == "before the last look":
                finish_the_backfill()
            found = exists()
            if written == "after the last look":
                finish_the_backfill()
            return found

        try:
            assert listed.wait(30)
            _delete(observe_project)
            _at_the_last_look(monkeypatch, look)
            counts = project_retirement.run_due(BUDGET)
        finally:
            resume.set()

    score.refresh_from_db()
    assert score.tracer_project_id is None
    assert (counts["projects"], counts["finished"], counts["failed"]) == (1, 1, 0)
    [report] = reports
    assert (report["updated"], report["skipped_deleted_project"]) == (0, 1)


@pytest.mark.django_db(transaction=True)
def test_a_deletion_waits_for_a_score_that_gets_the_project_and_marks_it(
    observe_project, user
):
    score = _score_without_a_project(observe_project, user)
    ready = Event()
    pid: list[int] = []

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            stamped = backfill_score_tracer_project._tag_score_ids(
                str(observe_project.pk), [str(score.pk)]
            )
            assert stamped == 1
            deletion = pool.submit(worker, lambda: _delete(observe_project), ready, pid)
            assert ready.wait(10)
            assert Project._meta.db_table in blocked_query(pid[0])
        deletion.result(timeout=30)

    score.refresh_from_db()
    assert score.tracer_project_id == observe_project.pk
    assert score.deleted is True


@pytest.mark.django_db(transaction=True)
def test_a_score_waits_for_the_deletion_in_flight_and_does_not_get_the_project(
    observe_project, user
):
    score = _score_without_a_project(observe_project, user)
    ready = Event()
    pid: list[int] = []

    def stamp():
        return backfill_score_tracer_project._tag_score_ids(
            str(observe_project.pk), [str(score.pk)]
        )

    with (
        patch("tracer.services.project_deletion.publish_project_invalidation"),
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        with transaction.atomic():
            _delete(observe_project)
            stamping = pool.submit(worker, stamp, ready, pid)
            assert ready.wait(10)
            assert Project._meta.db_table in blocked_query(pid[0])
        assert stamping.result(timeout=30) is None

    score.refresh_from_db()
    assert score.tracer_project_id is None


@pytest.mark.unit
@pytest.mark.django_db
def test_a_score_gets_its_project_without_naming_columns_an_old_schema_lacks(
    observe_project, user
):
    """The command also runs in a migration that is older than some columns of
    the project."""
    score = _score_without_a_project(observe_project, user)

    with CaptureQueriesContext(connection) as queries:
        stamped = backfill_score_tracer_project._tag_score_ids(
            str(observe_project.pk), [str(score.pk)]
        )

    assert stamped == 1
    statements = [query["sql"] for query in queries.captured_queries]
    assert any("FOR NO KEY UPDATE" in statement for statement in statements)
    assert not any("simulation_agent" in statement for statement in statements)


@pytest.mark.unit
@pytest.mark.django_db
@pytest.mark.parametrize(
    ("their_workspace", "score_has_one", "kept"),
    [
        ("another", True, False),
        ("the same", True, True),
        ("none", True, True),
        ("another", False, True),
    ],
)
def test_a_trace_of_another_workspace_does_not_keep_the_projects_score(
    observe_project,
    other_project,
    organization,
    workspace,
    user,
    clickhouse,
    their_workspace,
    score_has_one,
    kept,
):
    """Postgres knows the trace from the neighbour, ClickHouse from the project."""
    another = Workspace.objects.create(
        name="Another workspace", organization=organization
    )
    theirs = {"another": another, "the same": workspace, "none": None}[their_workspace]
    trace = Trace.no_workspace_objects.create(project=other_project, name="theirs")
    score, their_score = (
        _score(project, user, _label(project), trace.id, names_project=False)
        for project in (observe_project, other_project)
    )
    Score.no_workspace_objects.bulk_create([score, their_score])
    Project._base_manager.filter(pk=other_project.pk).update(workspace=theirs)
    Score.no_workspace_objects.filter(pk=their_score.pk).update(workspace=theirs)
    if not score_has_one:
        Score.no_workspace_objects.filter(pk=score.pk).update(workspace=None)
    clickhouse.owners = {
        ("traces", "id", str(trace.id), str(observe_project.pk), False)
    }

    # The write alone keeps it too, whatever was found before.
    left = project_rows.still_unstamped(
        Score.no_workspace_objects.filter(pk=score.pk),
        observe_project.pk,
        organization.pk,
    )
    assert left.exists() is not kept

    _delete(observe_project)
    project_retirement.run_due(BUDGET)

    assert _deleted(score) is not kept
    assert _job(observe_project).unresolved == (["unstamped_scores"] if kept else [])
    assert (_deleted(trace), _deleted(their_score)) == (False, False)


@pytest.mark.unit
@pytest.mark.django_db
@pytest.mark.parametrize("deleted_project", ["ours", "theirs"])
def test_the_trace_decides_between_two_projects_with_one_span_id(
    observe_project,
    other_project,
    score_on_a_shared_span_id,
    clickhouse,
    deleted_project,
):
    score = score_on_a_shared_span_id
    theirs = str(other_project.pk)
    clickhouse.owners = {
        ("spans", "trace_id", str(score.trace_id), theirs, False),
        ("spans", "id", "shared-span", theirs, False),
    }
    project = observe_project if deleted_project == "ours" else other_project

    _delete(project)
    project_retirement.run_due(BUDGET)

    assert _deleted(score) is (deleted_project == "theirs")
    assert _job(project).unresolved == []


@pytest.mark.unit
@pytest.mark.django_db
@pytest.mark.parametrize("table", ["spans", "traces", "trace_sessions"])
@pytest.mark.parametrize(
    ("speaks_against_it", "kept"),
    [(None, False), ("sibling", True), ("label", True), ("organization", True)],
)
def test_a_score_on_what_only_clickhouse_has_goes_when_the_owner_is_clear(
    observe_project, other_project, user, clickhouse, table, speaks_against_it, kept
):
    source_id = str(uuid.uuid4())
    score = _score(
        observe_project,
        user,
        _label(other_project if speaks_against_it == "label" else observe_project),
        None if table == "trace_sessions" else source_id,
        names_project=False,
    )
    if table == "trace_sessions":
        score.source_type = "trace_session"
        score.trace_session_id = source_id
    score.save()
    column = {"spans": "trace_id", "traces": "id"}.get(table, "trace_session_id")
    disputed = speaks_against_it == "organization"
    clickhouse.owners = {(table, column, source_id, str(observe_project.pk), disputed)}
    if speaks_against_it == "sibling":
        # It has no span with the id, only the trace or the session itself.
        table, column = (
            ("trace_sessions", "trace_session_id")
            if table == "trace_sessions"
            else ("traces", "id")
        )
        clickhouse.owners.add((table, column, source_id, str(other_project.pk), False))
    _delete(observe_project)

    project_retirement.run_due(BUDGET)

    assert _deleted(score) is not kept
    assert _job(observe_project).unresolved == (["unstamped_scores"] if kept else [])


@pytest.mark.unit
@pytest.mark.django_db
def test_a_label_of_the_project_alone_gets_its_score_reported(observe_project, user):
    score = _score(
        observe_project,
        user,
        _label(observe_project),
        uuid.uuid4(),
        names_project=False,
    )
    score.save()
    _delete(observe_project)

    project_retirement.run_due(BUDGET)

    # No store knows the trace any more.
    assert _deleted(score) is False
    assert _job(observe_project).unresolved == ["unstamped_scores"]


@pytest.mark.unit
@pytest.mark.django_db
def test_other_projects_are_asked_only_about_scores_that_may_be_the_projects(
    observe_project, other_project, user, clickhouse
):
    trace = Trace.no_workspace_objects.create(project=other_project, name="theirs")
    label = _label(other_project)
    _score(other_project, user, label, trace.id, names_project=False).save()
    _delete(observe_project)

    project_retirement.run_due(BUDGET)

    assert clickhouse.asked
    assert {projects for _read, projects in clickhouse.asked} == {
        (str(observe_project.pk),)
    }


@pytest.mark.unit
@pytest.mark.django_db
def test_a_lookup_goes_on_where_the_time_was_up(
    observe_project,
    other_project,
    organization,
    workspace,
    user,
    clickhouse,
    clock,
    monkeypatch,
):
    monkeypatch.setattr(project_retirement, "_LOOKUP_PROJECTS", 1)
    _project("Third", organization, workspace)
    trace = Trace.no_workspace_objects.create(project=observe_project, name="scored")
    score = _score(
        observe_project, user, _label(observe_project), trace.id, names_project=False
    )
    score.save()
    _delete(observe_project)
    ask = project_tombstones.projects_of_sources

    def slow_answer(*args):
        clock.now += 20
        return ask(*args)

    monkeypatch.setattr(project_tombstones, "projects_of_sources", slow_answer)

    for _ in range(20):
        before = len(clickhouse.asked)
        project_retirement.run_due(40)
        # No read starts once the time is up.
        assert len(clickhouse.asked) - before <= 2
        if _deleted(score):
            break

    assert _deleted(score) is True
    # Every project, in both tables that know traces, and none of them twice.
    projects = Project._base_manager.filter(organization=organization).count()
    assert len(clickhouse.asked) == len(set(clickhouse.asked)) == 2 * projects


@pytest.mark.unit
@pytest.mark.django_db
def test_projects_that_took_the_whole_budget_to_find_are_asked_about_next(
    observe_project, other_project, user, clickhouse, clock, monkeypatch
):
    trace = Trace.no_workspace_objects.create(project=observe_project, name="scored")
    score = _score(
        observe_project, user, _label(observe_project), trace.id, names_project=False
    )
    score.save()
    _delete(observe_project)
    events: list[str] = []
    find = project_rows.other_projects
    ask = project_tombstones.projects_of_sources

    def slow_find(*args, **kwargs):
        events.append("find")
        clock.now += 41
        return find(*args, **kwargs)

    def note_and_ask(projects, *args):
        events.append("ask ours" if projects == [str(observe_project.pk)] else "ask")
        return ask(projects, *args)

    monkeypatch.setattr(project_rows, "other_projects", slow_find)
    monkeypatch.setattr(project_tombstones, "projects_of_sources", note_and_ask)

    # Two tables know traces. Once the others are found the time is up, and
    # nothing is asked about them.
    assert project_retirement.run_due(40)["rows"] == 0
    assert events == ["ask ours", "ask ours", "find"]

    # They are not looked for again before the first table is asked.
    events.clear()
    assert project_retirement.run_due(40)["rows"] == 0
    assert events == ["ask", "find"]

    events.clear()
    assert project_retirement.run_due(40)["rows"] == 1
    assert events == ["ask"]
    assert _deleted(score) is True
    assert clickhouse.asked[-1][1] == (str(other_project.pk),)


@pytest.mark.unit
@pytest.mark.django_db
@pytest.mark.parametrize(
    ("stored", "rows"), [("the page", [0, 1]), ("the projects to ask about", [1])]
)
def test_owners_that_take_the_whole_budget_to_find_do_not_hold_up_a_score(
    observe_project, other_project, user, clickhouse, clock, monkeypatch, stored, rows
):
    trace = Trace.no_workspace_objects.create(project=observe_project, name="scored")
    score = _score(
        observe_project, user, _label(observe_project), trace.id, names_project=False
    )
    score.save()
    _delete(observe_project)
    if stored == "the projects to ask about":
        find = project_rows.other_projects

        def slow_find(*args, **kwargs):
            clock.now += 41
            return find(*args, **kwargs)

        with monkeypatch.context() as patched:
            patched.setattr(project_rows, "other_projects", slow_find)
            assert project_retirement.run_due(40)["rows"] == 0
        place = _job(observe_project).progress["at"]["unstamped_scores"]
        assert place["pending"] == [str(other_project.pk)]
    owners = project_rows.SourceOwners

    def slow_owners(*args):
        found = owners(*args)
        clock.now += 41
        return found

    monkeypatch.setattr(project_rows, "SourceOwners", slow_owners)

    # Every run gets further: owners are asked for once before the other
    # projects are, and once before the score is marked.
    assert [project_retirement.run_due(40)["rows"] for _ in rows] == rows
    assert _deleted(score) is True


@pytest.mark.unit
@pytest.mark.django_db
@pytest.mark.parametrize("change", ["project", "label", "trace"])
def test_a_score_that_names_something_else_meanwhile_is_kept(
    observe_project, other_project, user, monkeypatch, change
):
    trace, another = Trace.no_workspace_objects.bulk_create(
        [Trace(project=observe_project, name=name) for name in ("scored", "another")]
    )
    score = _score(
        observe_project, user, _label(observe_project), trace.id, names_project=False
    )
    score.save()
    changed = {
        "project": {"tracer_project_id": other_project.pk},
        "label": {"label": _label(other_project)},
        "trace": {"trace_id": another.id},
    }[change]
    _delete(observe_project)
    # Deleted by the request; the only batch left is the score's.
    held = project_retirement._Run.held

    def held_after_the_change(run):
        Score.no_workspace_objects.filter(pk=score.pk).update(**changed)
        return held(run)

    monkeypatch.setattr(project_retirement._Run, "held", held_after_the_change)

    assert project_retirement.run_due(BUDGET)["rows"] == 0
    assert _deleted(score) is False
    assert _job(observe_project).unresolved == ["unstamped_scores"]


@pytest.mark.unit
@pytest.mark.django_db
@pytest.mark.parametrize("model", [Trace, TraceSession])
def test_a_page_that_took_the_whole_budget_to_read_is_worked_off_next(
    observe_project, clock, monkeypatch, model
):
    monkeypatch.setattr(project_retirement, "INLINE_ROWS", 0)
    if model is Trace:
        result = _import(observe_project, "our-span")
    else:
        session = TraceSession.no_workspace_objects.create(project=observe_project)
        [result] = EvalLogger.no_workspace_objects.bulk_create(
            [EvalLogger(trace_session=session, target_type="session", output_float=0.5)]
        )
    read = project_retirement._page_behind
    reads = []

    def slow_read(rows, after):
        if rows.model is model:
            clock.now += 41
            reads.append(after)
        return read(rows, after)

    monkeypatch.setattr(project_retirement, "_page_behind", slow_read)
    _delete(observe_project)

    assert project_retirement.run_due(40)["rows"] == 0
    assert _deleted(result) is False

    assert project_retirement.run_due(40)["rows"] == 1
    assert _deleted(result) is True
    # The page was read once. What is behind it was read next.
    assert reads[0] is None and reads[1] is not None


# ---------------------------------------------------------------------------
# The ClickHouse steps
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.django_db
def test_work_waits_while_clickhouse_reads_are_off(
    observe_project, user, eval_template, clickhouse, monkeypatch, no_wait
):
    clickhouse.spans[date(2026, 12, 28)] = [_span(1)]
    monkeypatch.setattr(project_retirement, "INLINE_ROWS", 1)
    stored = _fill(observe_project, user, eval_template, 3)
    _delete(observe_project)
    assert _job(observe_project).needs_clickhouse is True
    enabled = project_tombstones.clickhouse_reads_enabled
    monkeypatch.setattr(project_tombstones, "clickhouse_reads_enabled", lambda: False)

    counts = project_retirement.run_due(BUDGET)

    # Postgres does not wait for it.
    assert _live(stored) == _each(0)
    assert (counts["failed"], counts["finished"]) == (1, 0)
    job = _job(observe_project)
    assert job.attempts == 1 and job.due_at > timezone.now()

    monkeypatch.setattr(project_tombstones, "clickhouse_reads_enabled", enabled)
    monkeypatch.setattr(
        project_tombstones,
        "write_spans",
        lambda rows: (clickhouse.written.extend(rows), clickhouse.spans.clear()),
    )
    _make_due(observe_project)
    counts = project_retirement.run_due(BUDGET)
    assert clickhouse.written == [_span(1)]
    assert (counts["failed"], counts["finished"]) == (0, 1)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("enabled", "host", "expected"),
    [(True, None, True), (False, "clickhouse", True), (False, None, False)],
)
def test_an_install_without_a_clickhouse_server_is_postgres_only(
    settings, enabled, host, expected
):
    settings.CLICKHOUSE = {"CH_ENABLED": enabled, "CH_HOST": host}
    settings.CLICKHOUSE_V2 = {"CH25_HOST": host}

    assert clickhouse_configured() is expected


@pytest.mark.unit
@pytest.mark.django_db
def test_a_day_that_took_the_whole_budget_to_find_is_worked_on_next(
    observe_project, clickhouse, clock, monkeypatch
):
    day = date(2026, 12, 28)
    clickhouse.spans[day] = [_span(1)]
    searches = []

    def slow_search(_project_id, first, _last):
        searches.append(first)
        if len(searches) > 1:
            return None
        clock.now += 41
        return day

    monkeypatch.setattr(project_tombstones, "next_span_day", slow_search)
    _delete(observe_project)

    # The search succeeds, and then the time is up.
    assert project_retirement.run_due(40)["rows"] == 0
    assert clickhouse.listed == []
    job = _job(observe_project)
    assert job.progress["at"]["clickhouse_spans"] == {"day": "2026-12-28"}
    assert (job.attempts, job.finished_at) == (0, None)

    assert project_retirement.run_due(40)["rows"] == 1
    assert clickhouse.written == [_span(1)]
    # It was not searched for again: the next search begins behind it.
    assert searches[:2] == [date(1970, 1, 1), date(2026, 12, 29)]


@pytest.mark.unit
@pytest.mark.django_db
def test_rows_that_took_the_whole_budget_to_list_are_written_by_the_next_run(
    observe_project, clickhouse, clock, monkeypatch
):
    clickhouse.spans[date(2026, 12, 28)] = [_span(1), _span(2)]
    monkeypatch.setattr(project_tombstones, "PAGE_ROWS", 1)
    listing = project_tombstones.live_span_keys

    def slow_listing(*args, **kwargs):
        clock.now += 41
        return listing(*args, **kwargs)

    monkeypatch.setattr(project_tombstones, "live_span_keys", slow_listing)
    read = project_tombstones.span_tombstones
    read_at = []

    def read_rows(*args, **kwargs):
        read_at.append(clock.now)
        return read(*args, **kwargs)

    monkeypatch.setattr(project_tombstones, "span_tombstones", read_rows)
    _delete(observe_project)

    # Nothing else is read once the listing has used up the time.
    assert project_retirement.run_due(40)["rows"] == 0
    assert read_at == []
    # The next run begins with what was listed and lists from behind it.
    assert project_retirement.run_due(40)["rows"] == 1
    assert clickhouse.written == [_span(1)]
    assert project_retirement.run_due(40)["rows"] == 1
    assert clickhouse.written == [_span(1), _span(2)]
    # Each page was read at the start of a run, which the listing before ended.
    assert read_at == [41, 82]


@pytest.mark.unit
@pytest.mark.django_db
def test_a_search_that_is_too_slow_looks_at_fewer_days(
    observe_project, clickhouse, monkeypatch
):
    day = date(1970, 1, 20)
    clickhouse.spans[day] = [_span(1)]
    search = project_tombstones.next_span_day
    refused = []

    def search_few_days(project_id, first, last):
        if first <= day and (last - first).days >= 4:
            refused.append((first, last))
            raise ReadDeadlineExceeded
        return search(project_id, first, last)

    monkeypatch.setattr(project_tombstones, "next_span_day", search_few_days)
    _delete(observe_project)

    counts = project_retirement.run_due(BUDGET)
    assert refused
    assert (counts["rows"], counts["failed"]) == (1, 0)
    assert clickhouse.written == [_span(1)]


@pytest.mark.unit
@pytest.mark.django_db
def test_a_day_that_is_too_slow_to_list_is_listed_in_parts(
    observe_project, clickhouse, monkeypatch
):
    clickhouse.spans[date(2026, 12, 28)] = []
    listing = project_tombstones.live_span_keys

    def list_few_hours(project_id, organization_id, hours, **kwargs):
        if hours.length > 6:
            raise ReadDeadlineExceeded
        return listing(project_id, organization_id, hours, **kwargs)

    monkeypatch.setattr(project_tombstones, "live_span_keys", list_few_hours)
    _delete(observe_project)

    assert project_retirement.run_due(BUDGET)["failed"] == 0
    assert [(hours.first, hours.length) for hours, _after in clickhouse.listed] == [
        (0, 6),
        (6, 6),
        (12, 6),
        (18, 6),
    ]


@pytest.mark.unit
@pytest.mark.django_db
def test_a_lost_worker_costs_one_batch(observe_project, clickhouse, monkeypatch):
    clickhouse.spans[date(2026, 12, 28)] = [_span(1), _span(2)]
    monkeypatch.setattr(project_tombstones, "PAGE_ROWS", 1)
    write = project_tombstones.write_spans

    def write_once(rows):
        if clickhouse.written:
            raise SystemExit
        write(rows)

    monkeypatch.setattr(project_tombstones, "write_spans", write_once)
    _delete(observe_project)
    with pytest.raises(SystemExit):
        project_retirement.run_due(BUDGET)
    assert clickhouse.written == [_span(1)]

    monkeypatch.setattr(project_tombstones, "write_spans", write)
    clickhouse.listed.clear()
    _make_due(observe_project)
    project_retirement.run_due(BUDGET)
    assert clickhouse.written == [_span(1), _span(2)]
    [(_hours, after)] = clickhouse.listed
    assert after is not None and tuple(after) == _span(1).place


@pytest.mark.unit
@pytest.mark.django_db
def test_a_step_that_keeps_failing_does_not_use_up_the_others_time(
    observe_project, clickhouse, clock, monkeypatch
):
    clickhouse.spans[date(2026, 12, 28)] = [_span(1)]

    def refuse(*_args, **_kwargs):
        clock.now += 60
        raise RuntimeError("ClickHouse is down")

    monkeypatch.setattr(project_tombstones, "live_trace_page", refuse)
    _delete(observe_project)

    # Traces come first and take all the time there is.
    assert project_retirement.run_due(40)["failed"] == 1
    job = _job(observe_project)
    assert job.attempts == 1 and job.due_at > timezone.now()
    assert clickhouse.written == []

    _make_due(observe_project)
    counts = project_retirement.run_due(40)
    assert clickhouse.written == [_span(1)]
    assert (counts["rows"], counts["failed"], counts["finished"]) == (1, 1, 0)
    job = _job(observe_project)
    assert "clickhouse_spans" in job.progress["done"]
    assert "clickhouse_traces" not in job.progress["done"]


@pytest.mark.unit
@pytest.mark.django_db
def test_steps_that_keep_failing_take_turns(
    observe_project, clickhouse, clock, monkeypatch
):
    tried = []

    def refuse(name):
        def read(*_args, **_kwargs):
            tried.append(name)
            clock.now += 60
            raise RuntimeError("ClickHouse is down")

        return read

    monkeypatch.setattr(project_tombstones, "live_trace_page", refuse("traces"))
    monkeypatch.setattr(project_tombstones, "next_span_day", refuse("spans"))
    _delete(observe_project)

    # Each try takes all the time of its run.
    for _ in range(5):
        _make_due(observe_project)
        assert project_retirement.run_due(40)["failed"] == 1

    assert tried == ["traces", "spans", "traces", "spans", "traces"]


@pytest.mark.unit
@pytest.mark.django_db
@pytest.mark.parametrize("score_arrives", [False, True])
def test_a_last_look_that_fails_is_tried_again_and_does_not_stop_the_others(
    observe_project, other_project, user, no_wait, monkeypatch, score_arrives
):
    score = _score_without_a_project(observe_project, user)
    looked: list[Any] = []

    def look(job, exists):
        looked.append(job.pk)
        if len(looked) == 1:
            raise OperationalError("what was read")
        return exists()

    _at_the_last_look(monkeypatch, look)
    log = Mock()
    monkeypatch.setattr(project_retirement, "logger", log)
    _delete(observe_project)
    _delete(other_project)

    counts = project_retirement.run_due(BUDGET)

    # The other project is finished in the same run.
    assert counts == {"projects": 2, "rows": 0, "finished": 1, "failed": 1}
    assert looked == [observe_project.pk, other_project.pk]
    assert _job(other_project).finished_at is not None
    job = _job(observe_project)
    assert (job.finished_at, job.attempts) == (None, 1)
    assert timedelta(0) < job.due_at - timezone.now() <= timedelta(minutes=1)
    assert set(job.progress["done"]) == set(project_retirement._STEPS)
    [failure] = log.error.call_args_list
    assert failure.kwargs["step"] == "last_look"
    assert failure.kwargs["error_type"] == "OperationalError"
    assert "what was read" not in str(failure)

    if score_arrives:
        Score.no_workspace_objects.filter(pk=score.pk).update(
            tracer_project_id=observe_project.pk
        )
    _make_due(observe_project)
    counts = project_retirement.run_due(BUDGET)

    # It looks anew. A score found then is marked by another pass, and a third
    # one finds nothing.
    assert (counts["projects"], counts["rows"]) == ((3, 1) if score_arrives else (1, 0))
    assert (counts["finished"], counts["failed"]) == (1, 0)
    assert _deleted(score) is score_arrives
    assert _job(observe_project).attempts == 0


@pytest.mark.unit
def test_the_schedule_runs_an_activity_the_worker_registers():
    from tfc.temporal.common import registry
    from tfc.temporal.drop_in.decorator import _ACTIVITY_WRAPPERS
    from tfc.temporal.schedules.manager import _build_schedule_for_config
    from tfc.temporal.schedules.tracer import TRACER_SCHEDULES
    from tracer.tasks.project_retirement import PASS_SECONDS, retire_deleted_projects

    [schedule] = [
        row for row in TRACER_SCHEDULES if row.schedule_id == "retire-deleted-projects"
    ]
    assert schedule.activity_name == retire_deleted_projects.name
    assert schedule.interval_seconds > PASS_SECONDS
    action = _build_schedule_for_config(schedule).action
    assert isinstance(action, ScheduleActionStartWorkflow)
    run_input: Any = action.args[0]
    # The next tick is the retry, and a lease outlasts the longest run.
    assert run_input.max_retries == 0
    assert run_input.time_limit < project_retirement._LEASE.total_seconds()
    assert "tracer.tasks.project_retirement" in registry.TEMPORAL_ACTIVITY_MODULES
    queue = registry.get_activities_for_queue(schedule.queue)
    assert _ACTIVITY_WRAPPERS[retire_deleted_projects.name] in queue


@pytest.mark.unit
def test_every_clickhouse_read_is_capped_and_of_the_named_projects(monkeypatch):
    calls = []

    def execute(query, params, **kwargs):
        calls.append((query, params, kwargs))
        day_search = "AS span_day" in query
        found = [{"n_rows": 0, "span_day": "1970-01-01"}] if day_search else []
        return SimpleNamespace(data=found)

    monkeypatch.setattr(
        project_tombstones,
        "V2AnalyticsQueryService",
        lambda: SimpleNamespace(execute_ch_query=execute),
    )
    day = date(2026, 12, 30)
    hours = project_tombstones.SpanHours(day, 0, 24)
    key = ("llm", "svc", 0, "trace-1", "span-1")
    assert project_tombstones.next_span_day("project-1", day, day) is None
    project_tombstones.live_span_keys("project-1", "org-1", hours, before=1)
    project_tombstones.live_span_keys(
        "project-1", "org-1", hours, before=1, after=(*key, 1)
    )
    project_tombstones.span_tombstones(
        "project-1",
        "org-1",
        hours,
        [project_tombstones.LiveSpan(key, 1, 1)],
        before=2,
    )
    project_tombstones.live_trace_page("project-1", before=1)
    for read in project_tombstones.SOURCE_READS:
        project_tombstones.projects_of_sources(
            ["project-1"], "org-1", read, ["source-1"]
        )
        assert f"FROM {read.table}\n" in calls[-1][0]
        assert f"WHERE {read.column} IN" in calls[-1][0]

    assert len(calls) == 6 + len(project_tombstones.SOURCE_READS)
    for query, params, kwargs in calls:
        assert "PREWHERE project_id " in query
        assert "project-1" in (params.get("project_id"), *params.get("project_ids", ()))
        assert 0 < kwargs["server_execution_cap_ms"] <= 60_000
        assert kwargs["settings"]["max_threads"] == 1


@pytest.mark.unit
def test_pages_are_cut_by_rows_and_not_by_keys(monkeypatch):
    monkeypatch.setattr(project_tombstones, "PAGE_ROWS", 2)
    spans = [
        project_tombstones.LiveSpan(("llm", "svc", 0, "trace", name), start, 1)
        for name, start in (("a", 1), ("b", 1), ("b", 2), ("b", 3), ("c", 1))
    ]

    pages = list(project_tombstones.span_pages(spans))

    assert [[(row.key[-1], row.start) for row in page] for page in pages] == [
        [("a", 1), ("b", 1)],
        [("b", 2), ("b", 3)],
        [("c", 1)],
    ]


def _answers(monkeypatch, *answers):
    """ClickHouse gives these answers, one a read."""
    left = iter(answers)
    monkeypatch.setattr(
        project_tombstones,
        "V2AnalyticsQueryService",
        lambda: SimpleNamespace(
            execute_ch_query=lambda *_args, **_kwargs: SimpleNamespace(data=next(left))
        ),
    )


def _key_row(name, **columns):
    return {
        "observation_type": "llm",
        "service_name": "svc",
        "hour_seconds": 0,
        "trace_id": "trace",
        "id": name,
        **columns,
    }


@pytest.mark.unit
def test_a_listing_goes_on_behind_the_last_start_it_has_room_for(monkeypatch):
    rows = [
        _key_row("a", first_starts=[(1, 7)], n_starts=1, n_foreign_rows=0),
        _key_row("b", first_starts=[(1, 7), (2, 8)], n_starts=3, n_foreign_rows=0),
        _key_row("c", first_starts=[(1, 7)], n_starts=1, n_foreign_rows=0),
    ]
    _answers(monkeypatch, rows)
    hours = project_tombstones.SpanHours(date(2026, 12, 30), 0, 24)

    found = project_tombstones.live_span_keys("project-1", "org-1", hours, before=9)

    assert [(span.key[-1], span.start, span.version) for span in found.spans] == [
        ("a", 1, 7),
        ("b", 1, 7),
        ("b", 2, 8),
    ]
    assert found.more and not found.contested
    assert found.after == ("llm", "svc", 0, "trace", "b", 2)


@pytest.mark.unit
def test_only_the_spans_of_one_page_that_were_asked_for_get_a_tombstone(monkeypatch):
    hours = project_tombstones.SpanHours(date(2026, 12, 30), 0, 24)
    a, b = (
        project_tombstones.LiveSpan(("llm", "svc", 0, "trace", name), 1, 7)
        for name in ("a", "b")
    )
    width = len(project_tombstones.CH_INSERT_COLUMNS)

    def row(name):
        return _key_row(name, start_us=1, row_version=7, span_row=[name] * width)

    def key(name, **columns):
        seen = {"live_version": 7, "gone_version": 0, "n_foreign_rows": 0}
        return _key_row(name, **{**seen, **columns})

    def tombstones(spans, *answers):
        _answers(monkeypatch, *answers)
        return project_tombstones.span_tombstones(
            "project-1", "org-1", hours, spans, before=9
        )

    both = tombstones([a, b], [row("a"), row("b")], [key("a"), key("b")])
    assert ([values[0] for values in both.rows], both.contested) == (["a", "b"], False)
    # Another organization stored a row of the second one after the listing.
    one = tombstones(
        [a, b], [row("a"), row("b")], [key("a"), key("b", n_foreign_rows=1)]
    )
    assert ([values[0] for values in one.rows], one.contested) == (["a"], True)
    # It was sent again after the deletion.
    one = tombstones([a, b], [row("a"), row("b")], [key("a"), key("b", live_version=9)])
    assert ([values[0] for values in one.rows], one.contested) == (["a"], False)

    with pytest.raises(RuntimeError, match="not asked for"):
        tombstones([a], [row("a"), row("b")], [key("a")])
    monkeypatch.setattr(project_tombstones, "PAGE_ROWS", 1)
    with pytest.raises(ValueError, match="one page"):
        tombstones([a, b])


@pytest.mark.unit
def test_the_version_of_a_deletion_is_its_exact_microsecond():
    moment = datetime(2026, 12, 30, 12, 0, 0, 123457, tzinfo=UTC)

    version = project_tombstones.version_at(moment)

    assert version % 1_000_000_000 == 123_457_000
    assert version // 1_000_000_000 == int(moment.replace(microsecond=0).timestamp())
