"""Source retirement and Instant reconciliation share real PostgreSQL fences.

Only remote boundaries are faked. Worker threads use independent DB connections;
pg_blocking_pids proves the interleaving rather than relying on a sleep.
"""

import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from types import SimpleNamespace
from unittest import mock

import pytest
from django.db import close_old_connections, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from mcp_server.api_executor import load_urlconf_outside_workspace
from tfc.temporal.eval_tasks.activities import _requeue_lost_entry_sync
from tfc.tests.lagging_replica import lagging_replica  # noqa: F401  (fixture)
from tracer.models.eval_task import EvalTask, EvalTaskStatus
from tracer.models.insights import InsightRun, InsightUnit
from tracer.models.instant_eval import InstantEvalAnswer, InstantEvalRow, InstantEvalRun
from tracer.models.observation_span import EvalEntryStatus, EvalLogger, ObservationSpan
from tracer.models.project import Project
from tracer.models.project_version import ProjectVersion, ProjectVersionWinner
from tracer.models.trace import Trace
from tracer.models.trace_annotation import TraceAnnotation
from tracer.models.trace_error_analysis import ErrorClusterTraces
from tracer.models.trace_session import TraceSession
from tracer.services import analysis_retention as retention
from tracer.services import instant_eval_answers
from tracer.services.eval_tasks import entries, reconciler
from tracer.services.eval_tasks.running_task import InactiveTask
from tracer.services.instant_eval_rows import RUN_MARKER
from tracer.tests.test_analysis_retention import expired, instant, report
from tracer.tests.test_eval_membership_retire import _failing_eval, _issue
from tracer.views import trace as trace_view
from tracer.views.project_version import _soft_delete_project_version_tree

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def external_edges(monkeypatch):
    assert connection.vendor == "postgresql"
    # A collector delete imports the task modules before it takes a lock. Made
    # first by the second connection, that could take longer than
    # ``blocked_query`` waits for it; the routes import them.
    load_urlconf_outside_workspace()
    monkeypatch.setattr("tfc.ee_gates.forget_analysis_evidence", lambda run_id: None)
    monkeypatch.setattr(
        "tracer.services.project_deletion._pause_eval_task_workflows", lambda ids: None
    )
    monkeypatch.setattr(
        retention,
        "_session_aliases",
        lambda ids: {value: value for value in retention._uuids(ids)},
    )


@pytest.fixture
def source(project, project_version, trace, custom_eval_config, monkeypatch):
    session = TraceSession.objects.create(project=project)
    trace.session = session
    trace.save(update_fields=["session"])
    span = ObservationSpan.objects.create(
        id=uuid.uuid4().hex[:16],
        project=project,
        trace=trace,
        name="root",
        observation_type="llm",
        start_time=timezone.now(),
    )
    task, run, row = instant(project, timezone.now(), row_id=str(trace.id))
    task.filters = {RUN_MARKER: str(run.id)}
    task.save(update_fields=["filters"])
    task.evals.add(custom_eval_config)
    _, insight, unit = report(project, timezone.now())
    unit.unit_id = str(session.id)
    unit.save(update_fields=["unit_id"])
    winner = ProjectVersionWinner.objects.create(
        project=project, winner_version=project_version
    )
    # CH may retain a root after its PG tombstone. Exercise the real resolver,
    # task lock, FK shaping and materialization with that stale remote response.
    reader = mock.Mock()
    reader.list_root_spans_by_trace_ids.return_value = {
        str(trace.id): {"id": span.id, "trace_id": str(trace.id)}
    }
    monkeypatch.setattr(entries, "get_reader", lambda: reader)
    return SimpleNamespace(
        project=project,
        version=project_version,
        trace=trace,
        session=session,
        span=span,
        task=task,
        run=run,
        row=row,
        insight=insight,
        winner=winner,
        config=custom_eval_config,
        reader=reader,
    )


def delete_source(source, edge):
    if edge == "trace":
        return trace_view._soft_delete_trace_tree([source.trace])
    return _soft_delete_project_version_tree([source.version])


def add_membership(source):
    entry = _failing_eval(source.config, source.span, str(source.task.id))
    issue = _issue(source.project, source.config, error_count=1, total_events=1)
    member = ErrorClusterTraces.objects.create(
        cluster=issue, trace=source.trace, eval_logger=entry
    )
    return entry, member


def assert_retired(source):
    for obj in (source.trace, source.span, source.task):
        obj.refresh_from_db()
        assert obj.deleted and obj.deleted_at is not None
    source.project.refresh_from_db()
    assert source.project.analysis_source_generation == 1
    source.run.refresh_from_db()
    assert source.run.cancelled_at is not None
    assert not EvalLogger.no_workspace_objects.filter(trace=source.trace).exists()
    # Soft delete only: the fixture's row and answer stay behind the deleted
    # task, and no late answer copy lands on them.
    assert source.task.status == EvalTaskStatus.DELETED
    rows = InstantEvalRow.objects.filter(task=source.task)
    assert list(rows.values_list("pk", flat=True)) == [source.row.pk]
    assert InstantEvalAnswer.objects.filter(task=source.task).count() == 1
    assert not InstantEvalAnswer.objects.filter(config_id=source.config.id).exists()
    expired(source.insight)


def worker(operation, ready, pid):
    close_old_connections()
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            pid.append(cursor.fetchone()[0])
            cursor.execute("SET lock_timeout = '10s'")
        ready.set()
        return operation()
    finally:
        connection.close()


def blocked_query(pid):
    # Postgres reads the query before it looks at the locks, so one look can
    # name the statement before the one that waits: two looks have to agree.
    seen = None
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_stat_clear_snapshot()")
            cursor.execute(
                "SELECT query FROM pg_stat_activity WHERE pid = %s "
                "AND cardinality(pg_blocking_pids(pid)) > 0",
                [pid],
            )
            row = cursor.fetchone()
        if row and row == seen:
            return row[0]
        seen = row
        time.sleep(0.02)
    pytest.fail("second connection did not block on the expected fence")


def assert_no_descendant_writes(pid, models):
    # MVCC hides another transaction's writes. Relation locks reveal whether
    # it has already attempted a descendant mutation before taking its fence.
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT c.relname FROM pg_locks l "
            "JOIN pg_class c ON c.oid = l.relation "
            "WHERE l.pid = %s AND l.granted "
            "AND l.mode = 'RowExclusiveLock' AND c.relname = ANY(%s)",
            [pid, [model._meta.db_table for model in models]],
        )
        assert cursor.fetchall() == []


@pytest.mark.parametrize("edge", ["trace", "version"])
def test_delete_locks_project_before_changing_descendants(source, edge):
    ready, pid = Event(), []
    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            Project._base_manager.select_for_update(no_key=True).get(
                pk=source.project.pk
            )
            result = pool.submit(
                worker, lambda: delete_source(source, edge), ready, pid
            )
            assert ready.wait(5)
            sql = blocked_query(pid[0])
            assert Project._meta.db_table in sql and "FOR NO KEY UPDATE" in sql
            assert_no_descendant_writes(
                pid[0],
                (
                    Trace,
                    ObservationSpan,
                    ProjectVersion,
                    ProjectVersionWinner,
                    EvalTask,
                    EvalLogger,
                    InstantEvalRun,
                    InstantEvalRow,
                    InstantEvalAnswer,
                    InsightRun,
                    InsightUnit,
                    TraceAnnotation,
                    ErrorClusterTraces,
                ),
            )
            for obj in (source.trace, source.span, source.version, source.task):
                obj.refresh_from_db()
                assert not obj.deleted
            assert InstantEvalAnswer.objects.filter(task=source.task).exists()
        result.result(timeout=10)
    assert_retired(source)


@pytest.mark.parametrize("edge", ["trace", "version"])
@pytest.mark.parametrize("require_running", [False, True])
def test_applying_reconcile_finishes_before_retirement_and_is_swept(
    source, edge, require_running
):
    ready, pid, pending = Event(), [], []
    root_response = source.reader.list_root_spans_by_trace_ids.return_value
    with ThreadPoolExecutor(max_workers=1) as pool:

        def roots(*args, **kwargs):
            # The production reconcile already holds its task/config locks.
            pending.append(
                pool.submit(worker, lambda: delete_source(source, edge), ready, pid)
            )
            assert ready.wait(5)
            sql = blocked_query(pid[0])
            assert EvalTask._meta.db_table in sql and "UPDATE" in sql
            assert_no_descendant_writes(
                pid[0], (Trace, ObservationSpan, EvalLogger, TraceAnnotation)
            )
            source.span.refresh_from_db()
            assert not source.span.deleted
            return root_response

        source.reader.list_root_spans_by_trace_ids.side_effect = roots
        result = reconciler.reconcile(source.task, require_running=require_running)
        assert result.created == 1
        pending[0].result(timeout=10)
    # Prove the row was inserted, then soft-deleted, not merely skipped.
    assert (
        EvalLogger._base_manager.filter(trace=source.trace, deleted=True).count() == 1
    )
    assert_retired(source)


@pytest.mark.parametrize("edge", ["trace", "version"])
@pytest.mark.parametrize("require_running", [False, True])
def test_buffered_reconcile_cannot_write_after_retirement(
    source, monkeypatch, edge, require_running
):
    ready, selected, apply, pid = Event(), Event(), Event(), []
    resolve = reconciler.resolve_desired_rows
    sweep = trace_view.soft_delete_eval_results

    def resolve_then_wait(*args, **kwargs):
        rows = resolve(*args, **kwargs)
        assert rows.matched_ids == (str(source.trace.id),)
        selected.set()
        assert apply.wait(10)
        return rows

    def sweep_while_reconcile_waits(results):
        # Retirement has updated the task, but the outer delete is uncommitted.
        apply.set()
        sql = blocked_query(pid[0])
        assert sql.lstrip().upper().startswith("SELECT ")
        assert EvalTask._meta.db_table in sql
        # Prove the row lock via pg_stat_activity/pg_locks rather than a
        # "FOR UPDATE" suffix that pg_stat_activity.query truncates at 1024 B.
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT wait_event_type, pg_backend_pid() = ANY(pg_blocking_pids(pid)) "
                "FROM pg_stat_activity WHERE pid = %s",
                [pid[0]],
            )
            wait_event_type, blocked_by_us = cursor.fetchone()
            assert wait_event_type == "Lock" and blocked_by_us
            cursor.execute(
                "SELECT EXISTS ("
                "  SELECT 1 FROM pg_locks "
                "  WHERE pid = %s AND NOT granted "
                "    AND locktype IN ('transactionid', 'tuple')"
                "), EXISTS ("
                "  SELECT 1 FROM pg_locks "
                "  WHERE pid = %s AND granted AND mode = 'RowShareLock' "
                "    AND relation = %s::regclass"
                ")",
                [pid[0], pid[0], EvalTask._meta.db_table],
            )
            waiting_on_row_lock, holds_row_share_on_task = cursor.fetchone()
            assert waiting_on_row_lock and holds_row_share_on_task
        return sweep(results)

    monkeypatch.setattr(reconciler, "resolve_desired_rows", resolve_then_wait)
    monkeypatch.setattr(
        trace_view, "soft_delete_eval_results", sweep_while_reconcile_waits
    )
    refused = InactiveTask if require_running else EvalTask.DoesNotExist
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(
            worker,
            lambda: reconciler.reconcile(source.task, require_running=require_running),
            ready,
            pid,
        )
        try:
            assert ready.wait(5) and selected.wait(5)
            delete_source(source, edge)
        finally:
            apply.set()
        with pytest.raises(refused):
            result.result(timeout=10)
    source.reader.list_root_spans_by_trace_ids.assert_not_called()
    assert_retired(source)


@pytest.fixture
def delete_collector_trace(source, monkeypatch):
    """The delete of a trace known only by its id: a collector's trace has no
    Postgres row, but Ask runs and eval results that point at it."""
    from tracer.services import trace_delete
    from tracer.services.clickhouse.v2 import collector_tombstones

    monkeypatch.setattr(collector_tombstones, "tombstone_trace_rows", mock.Mock())
    monkeypatch.setattr(collector_tombstones, "session_ids_of_traces", lambda *args: [])
    return lambda **deleted: trace_delete._retire_ch_only_dependents(
        source.project, [str(source.trace.id)], **deleted
    )


def _results(source, **filters):
    return EvalLogger._base_manager.filter(trace=source.trace, **filters)


def test_a_collector_delete_takes_the_project_before_what_it_looks_for(
    source, delete_collector_trace
):
    """An Ask run that read the trace while the delete waited goes with the
    rest, results and all."""
    add_membership(source)
    ready, pid = Event(), []
    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            Project._base_manager.select_for_update(no_key=True).get(
                pk=source.project.pk
            )
            result = pool.submit(worker, delete_collector_trace, ready, pid)
            assert ready.wait(5)
            assert Project._meta.db_table in blocked_query(pid[0])
            assert_no_descendant_writes(
                pid[0],
                (EvalLogger, EvalTask, InstantEvalRun, InsightRun, TraceAnnotation),
            )
            late, _, _ = instant(
                source.project, timezone.now(), row_id=str(source.trace.id)
            )
            _failing_eval(source.config, source.span, str(late.id))
        result.result(timeout=10)
    late.refresh_from_db()
    assert late.deleted
    assert _results(source, deleted=True).count() == 2


def test_a_collector_delete_takes_the_results_of_the_ask_run_it_ends(
    source, delete_collector_trace
):
    """Ending the run marks its eval task deleted: its results are still
    found, and go with it."""
    entry, _ = add_membership(source)

    delete_collector_trace()

    source.task.refresh_from_db()
    entry.refresh_from_db()
    assert source.task.deleted and entry.deleted


@pytest.mark.parametrize(
    ("run", "result", "goes"),
    [("before", "before", True), ("before", "since", True), ("since", "since", False)],
)
def test_a_collector_delete_takes_the_results_of_an_ask_run_that_had_ended(
    source, delete_collector_trace, run, result, goes
):
    """The delete of another trace ended the run and left its results on this
    one. They go now, however new, but for a run made since the deletion:
    that one read what was sent again."""
    cutoff, minute = timezone.now(), timedelta(minutes=1)
    at = {"before": cutoff - minute, "since": cutoff + minute}
    entry, _ = add_membership(source)
    EvalTask._base_manager.filter(pk=source.task.pk).update(created_at=at[run])
    _results(source).update(created_at=at[result])
    assert retention.fence_analysis_sources(source.project) == 1
    entry.refresh_from_db()
    assert not entry.deleted

    delete_collector_trace(cutoff=cutoff)

    entry.refresh_from_db()
    assert entry.deleted is goes


@pytest.mark.parametrize("timed", [False, True])
def test_a_result_stored_during_a_collector_delete_is_swept_with_the_rest(
    source, delete_collector_trace, timed
):
    """A reconcile that holds the Ask run's task stores the result it has
    read. The delete waits for it, so its sweep must come after that wait,
    and take it though it is newer than the deletion."""
    ready, pid, pending = Event(), [], []
    root_response = source.reader.list_root_spans_by_trace_ids.return_value
    with ThreadPoolExecutor(max_workers=1) as pool:

        def roots(*args, **kwargs):
            deleted = {"cutoff": timezone.now()} if timed else {}
            pending.append(
                pool.submit(
                    worker, lambda: delete_collector_trace(**deleted), ready, pid
                )
            )
            assert ready.wait(5)
            assert EvalTask._meta.db_table in blocked_query(pid[0])
            return root_response

        source.reader.list_root_spans_by_trace_ids.side_effect = roots
        assert reconciler.reconcile(source.task).created == 1
        pending[0].result(timeout=10)

    assert _results(source, deleted=True).count() == 1
    assert not _results(source, deleted=False).exists()


def test_a_collector_delete_keeps_what_a_task_that_goes_on_stored_since(
    source, delete_collector_trace
):
    """The trace can be sent again: an eval task that is no Ask run reads it
    then, and only what was stored before the deletion goes."""

    def stored():
        task = EvalTask.objects.create(
            project=source.project,
            name="Answers",
            filters={},
            sampling_rate=100,
            run_type=source.task.run_type,
            row_type="traces",
        )
        return _failing_eval(source.config, source.span, str(task.id))

    before = stored()
    cutoff = timezone.now()
    since = stored()

    delete_collector_trace(cutoff=cutoff)

    before.refresh_from_db()
    since.refresh_from_db()
    assert (before.deleted, since.deleted) == (True, False)


def test_a_late_collector_delete_tells_the_runs_that_ended_since_by_their_age(
    source, delete_collector_trace
):
    """Another delete has ended two Ask runs by the time this one takes the
    project, and both hold a result newer than this deletion. The run made
    before it read the spans it deleted; the one made since read the trace
    sent again, and keeps its result."""
    older, _, _ = instant(source.project, timezone.now())
    cutoff = timezone.now()
    newer, _, _ = instant(source.project, timezone.now())
    results = [
        _failing_eval(source.config, source.span, str(task.id))
        for task in (older, newer)
    ]
    for task in (older, newer):
        retention._retire_instant_task(
            task.id, organization_id=source.project.organization_id
        )

    delete_collector_trace(cutoff=cutoff)

    for result in results:
        result.refresh_from_db()
    assert [result.deleted for result in results] == [True, False]


def test_a_collector_delete_does_not_go_through_every_run_that_has_ended(
    source, delete_collector_trace
):
    """A project keeps its ended Ask runs for good, and this holds the
    project: it asks only about tasks with a result on the trace."""
    entry, _ = add_membership(source)
    other, _, _ = instant(source.project, timezone.now())
    retention._retire_instant_task(
        other.id, organization_id=source.project.organization_id
    )

    with CaptureQueriesContext(connection) as asked:
        delete_collector_trace(cutoff=timezone.now())

    entry.refresh_from_db()
    assert entry.deleted
    assert not [query for query in asked if str(other.id) in query["sql"]]


def test_a_collector_delete_takes_a_result_the_read_replica_does_not_have_yet(
    lagging_replica,  # noqa: F811
    source,
    delete_collector_trace,
):
    """The run's only result on the trace was stored just before the delete.
    The delete succeeds, so nothing looks for it again."""
    lagging_replica.freeze()
    entry, member = add_membership(source)
    assert not _results(source).exists()

    delete_collector_trace(cutoff=timezone.now())

    for row in (source.task, entry, member):
        row.refresh_from_db(using="default")
        assert row.deleted


@pytest.mark.parametrize("edge", ["trace", "version"])
@pytest.mark.parametrize("ended", ["by-this-delete", "before-it"])
def test_a_delete_takes_what_an_ended_ask_run_stored_on_the_trace(source, edge, ended):
    """Ending the run marks its eval task deleted. Its result on the trace is
    still found by that task when the eval is of another project; what that
    project's own task stored under the same trace id stays."""
    other = Project.objects.create(
        name="Another project",
        organization=source.project.organization,
        workspace=source.project.workspace,
        model_type=source.project.model_type,
        trace_type=source.project.trace_type,
    )
    config = source.config.__class__.objects.create(
        name="Another project's eval",
        project=other,
        eval_template=source.config.eval_template,
    )
    theirs, _, _ = instant(other, timezone.now())
    entry = _failing_eval(config, source.span, str(source.task.id))
    kept = _failing_eval(config, source.span, str(theirs.id))
    if ended == "before-it":
        retention._retire_instant_task(
            source.task.id, organization_id=source.project.organization_id
        )

    delete_source(source, edge)

    for obj in (source.task, entry, theirs, kept):
        obj.refresh_from_db()
    assert source.task.deleted and entry.deleted
    assert not theirs.deleted and not kept.deleted


@pytest.fixture
def delete_collector_trace(source, monkeypatch):
    """The delete of a trace known only by its id: a collector's trace has no
    Postgres row, but Ask runs and eval results that point at it."""
    from tracer.services import trace_delete
    from tracer.services.clickhouse.v2 import collector_tombstones

    monkeypatch.setattr(collector_tombstones, "session_ids_of_traces", lambda *args: [])
    return lambda **deleted: trace_delete._retire_ch_only_dependents(
        source.project, [str(source.trace.id)], **deleted
    )


def _results(source, **filters):
    return EvalLogger._base_manager.filter(trace=source.trace, **filters)


def test_a_collector_delete_takes_the_project_before_what_it_looks_for(
    source, delete_collector_trace
):
    """An Ask run that read the trace while the delete waited goes with the
    rest, results and all."""
    add_membership(source)
    ready, pid = Event(), []
    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            Project._base_manager.select_for_update(no_key=True).get(
                pk=source.project.pk
            )
            result = pool.submit(worker, delete_collector_trace, ready, pid)
            assert ready.wait(5)
            assert Project._meta.db_table in blocked_query(pid[0])
            assert_no_descendant_writes(
                pid[0],
                (EvalLogger, EvalTask, InstantEvalRun, InsightRun, TraceAnnotation),
            )
            late, _, _ = instant(
                source.project, timezone.now(), row_id=str(source.trace.id)
            )
            _failing_eval(source.config, source.span, str(late.id))
        result.result(timeout=10)
    late.refresh_from_db()
    assert late.deleted
    assert _results(source, deleted=True).count() == 2


def test_a_collector_delete_takes_the_results_of_the_ask_run_it_ends(
    source, delete_collector_trace
):
    """Ending the run marks its eval task deleted: its results are still
    found, and go with it."""
    entry, _ = add_membership(source)

    delete_collector_trace()

    source.task.refresh_from_db()
    entry.refresh_from_db()
    assert source.task.deleted and entry.deleted


@pytest.mark.parametrize("timed", [False, True])
def test_a_result_stored_during_a_collector_delete_is_swept_with_the_rest(
    source, delete_collector_trace, timed
):
    """A reconcile that holds the Ask run's task stores the result it has
    read. The delete waits for it, so its sweep must come after that wait,
    and take it though it is newer than the deletion."""
    ready, pid, pending = Event(), [], []
    root_response = source.reader.list_root_spans_by_trace_ids.return_value
    with ThreadPoolExecutor(max_workers=1) as pool:

        def roots(*args, **kwargs):
            deleted = {"cutoff": timezone.now()} if timed else {}
            pending.append(
                pool.submit(
                    worker, lambda: delete_collector_trace(**deleted), ready, pid
                )
            )
            assert ready.wait(5)
            assert EvalTask._meta.db_table in blocked_query(pid[0])
            return root_response

        source.reader.list_root_spans_by_trace_ids.side_effect = roots
        assert reconciler.reconcile(source.task).created == 1
        pending[0].result(timeout=10)

    assert _results(source, deleted=True).count() == 1
    assert not _results(source, deleted=False).exists()


def test_a_collector_delete_keeps_what_a_task_that_goes_on_stored_since(
    source, delete_collector_trace
):
    """The trace can be sent again: an eval task that is no Ask run reads it
    then, and only what was stored before the deletion goes."""

    def stored():
        task = EvalTask.objects.create(
            project=source.project,
            name="Answers",
            filters={},
            sampling_rate=100,
            run_type=source.task.run_type,
            row_type="traces",
        )
        return _failing_eval(source.config, source.span, str(task.id))

    before = stored()
    cutoff = timezone.now()
    since = stored()

    delete_collector_trace(cutoff=cutoff)

    before.refresh_from_db()
    since.refresh_from_db()
    assert (before.deleted, since.deleted) == (True, False)


def test_a_late_collector_delete_tells_the_runs_that_ended_since_by_their_age(
    source, delete_collector_trace
):
    """Another delete has ended two Ask runs by the time this one takes the
    project, and both hold a result newer than this deletion. The run made
    before it read the spans it deleted; the one made since read the trace
    sent again, and keeps its result."""
    older, _, _ = instant(source.project, timezone.now())
    cutoff = timezone.now()
    newer, _, _ = instant(source.project, timezone.now())
    results = [
        _failing_eval(source.config, source.span, str(task.id))
        for task in (older, newer)
    ]
    for task in (older, newer):
        retention._retire_instant_task(
            task.id, organization_id=source.project.organization_id
        )

    delete_collector_trace(cutoff=cutoff)

    for result in results:
        result.refresh_from_db()
    assert [result.deleted for result in results] == [True, False]


def test_a_collector_delete_does_not_go_through_every_run_that_has_ended(
    source, delete_collector_trace
):
    """A project keeps its ended Ask runs for good, and this holds the
    project: it asks only about tasks with a result on the trace."""
    entry, _ = add_membership(source)
    other, _, _ = instant(source.project, timezone.now())
    retention._retire_instant_task(
        other.id, organization_id=source.project.organization_id
    )

    with CaptureQueriesContext(connection) as asked:
        delete_collector_trace(cutoff=timezone.now())

    entry.refresh_from_db()
    assert entry.deleted
    assert not [query for query in asked if str(other.id) in query["sql"]]


def test_a_collector_delete_takes_a_result_the_read_replica_does_not_have_yet(
    lagging_replica,  # noqa: F811
    source,
    delete_collector_trace,
):
    """The run's only result on the trace was stored just before the delete.
    The delete succeeds, so nothing looks for it again."""
    lagging_replica.freeze()
    entry, member = add_membership(source)
    assert not _results(source).exists()

    delete_collector_trace(cutoff=timezone.now())

    for row in (source.task, entry, member):
        row.refresh_from_db(using="default")
        assert row.deleted


@pytest.mark.parametrize("edge", ["trace", "version"])
def test_lost_worker_recovery_releases_entry_before_answer_copy(
    source, monkeypatch, edge
):
    entry, _ = add_membership(source)
    EvalLogger.no_workspace_objects.filter(pk=entry.pk).update(
        status=EvalEntryStatus.RUNNING,
        attempts=1,
        updated_at=timezone.now(),
    )
    ready, entry_locked, permit_terminal, pid = Event(), Event(), Event(), []
    terminal = entries.mark_terminal
    sweep = trace_view.soft_delete_eval_results
    record_answer = instant_eval_answers.record_answer
    copy_failures = []

    def copy_without_lock_failure(entry_id):
        try:
            return record_answer(entry_id)
        except Exception as exc:
            # The best-effort boundary swallows copy errors. Observe them here
            # so a deadlock victim inside its savepoint cannot make this pass.
            copy_failures.append(type(exc))
            raise

    copy = mock.Mock(side_effect=copy_without_lock_failure)
    monkeypatch.setattr(instant_eval_answers, "record_answer", copy)

    def terminal_while_entry_locked(*args, **kwargs):
        # The real recovery activity already holds this entry FOR UPDATE.
        entry_locked.set()
        assert permit_terminal.wait(10)
        return terminal(*args, **kwargs)

    def sweep_after_run_retirement(results):
        # The delete now holds the run/task locks until its outer commit.
        # Let recovery finish while its entry is still locked. An immediate
        # answer copy would wait on our run while this sweep waits on its entry.
        source.run.refresh_from_db()
        assert source.run.cancelled_at is not None
        assert entry_locked.is_set()
        permit_terminal.set()
        return sweep(results)

    monkeypatch.setattr(entries, "mark_terminal", terminal_while_entry_locked)
    monkeypatch.setattr(
        trace_view, "soft_delete_eval_results", sweep_after_run_retirement
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        recovery = pool.submit(
            worker, lambda: _requeue_lost_entry_sync(str(entry.pk)), ready, pid
        )
        try:
            assert ready.wait(5) and entry_locked.wait(5)
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '10s'")
                delete_source(source, edge)
        finally:
            permit_terminal.set()
        result = recovery.result(timeout=10)
    assert result == {
        "entry_id": str(entry.pk),
        "status": str(EvalEntryStatus.ERRORED),
    }
    copy.assert_called_once_with(entry.pk)
    assert copy_failures == []
    assert_retired(source)


@pytest.mark.parametrize("edge", ["trace", "version"])
@pytest.mark.parametrize("copy", ["record_answer", "record_answers"])
def test_answer_copy_after_run_lock_wait_sees_retirement(source, edge, copy):
    entry, _ = add_membership(source)

    def copy_answer():
        if copy == "record_answer":
            return instant_eval_answers.record_answer(entry.pk)
        return instant_eval_answers.record_answers(source.task.id, [entry.pk])

    late = InstantEvalAnswer.objects.filter(config_id=source.config.id)
    # Control: on the live task this settled entry is copied onto the kept row,
    # so the refusal below comes from the fence, not from a mismatch.
    assert copy_answer() == 1
    assert list(late.values_list("row_id", flat=True)) == [source.row.pk]
    late.delete()
    ready, pid = Event(), []
    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            # Retirement holds the run lock and has marked the task deleted.
            delete_source(source, edge)
            result = pool.submit(worker, copy_answer, ready, pid)
            assert ready.wait(5)
            # The copy now waits on the run lock (record_answer has already
            # read its live entry). The activity text can be cut before FOR
            # UPDATE; the table name is enough.
            assert InstantEvalRun._meta.db_table in blocked_query(pid[0])
        # Retirement has committed. After the wait READ COMMITTED re-reads only
        # the locked run, not the joined task: a separate task re-check refuses.
        assert result.result(timeout=10) == 0
    assert not late.exists()
    assert_retired(source)


@pytest.mark.parametrize("enclosing", [False, True])
def test_answer_copy_is_immediate_only_without_an_enclosing_transaction(
    monkeypatch, enclosing
):
    copy = mock.Mock()
    monkeypatch.setattr(instant_eval_answers, "is_instant_task", lambda task_id: True)
    monkeypatch.setattr(instant_eval_answers, "record_answer", copy)
    if enclosing:
        with transaction.atomic():
            entries._record_instant_answer("entry", "task")
            copy.assert_not_called()
    else:
        entries._record_instant_answer("entry", "task")
    copy.assert_called_once_with("entry")


@pytest.mark.parametrize("savepoint", [False, True])
def test_rolled_back_answer_copy_is_discarded(monkeypatch, savepoint):
    copy = mock.Mock()
    monkeypatch.setattr(instant_eval_answers, "is_instant_task", lambda task_id: True)
    monkeypatch.setattr(instant_eval_answers, "record_answer", copy)

    def rollback():
        with transaction.atomic():
            entries._record_instant_answer("rolled-back", "task")
            copy.assert_not_called()
            raise ValueError("synthetic rollback")

    if savepoint:
        with transaction.atomic():
            with pytest.raises(ValueError, match="synthetic rollback"):
                rollback()
            entries._record_instant_answer("committed", "task")
            copy.assert_not_called()
        copy.assert_called_once_with("committed")
    else:
        with pytest.raises(ValueError, match="synthetic rollback"):
            rollback()
        copy.assert_not_called()


@pytest.mark.parametrize("enclosing", [False, True])
def test_answer_copy_failure_remains_best_effort(monkeypatch, enclosing):
    copy = mock.Mock(side_effect=RuntimeError("synthetic copy failure"))
    monkeypatch.setattr(instant_eval_answers, "is_instant_task", lambda task_id: True)
    monkeypatch.setattr(instant_eval_answers, "record_answer", copy)
    if enclosing:
        with transaction.atomic():
            entries._record_instant_answer("entry", "task")
            copy.assert_not_called()
    else:
        entries._record_instant_answer("entry", "task")
    copy.assert_called_once_with("entry")
    # A failed derived copy neither escapes commit nor poisons the connection.
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")
        assert cursor.fetchone() == (1,)


def test_live_instant_reconcile_still_materializes(source):
    result = reconciler.reconcile(source.task, require_running=True)
    assert result.created == 1
    assert EvalLogger.no_workspace_objects.filter(trace=source.trace).count() == 1
    assert InstantEvalRow.objects.filter(task=source.task).exists()
    assert InstantEvalAnswer.objects.filter(task=source.task).exists()
    source.project.refresh_from_db()
    assert source.project.analysis_source_generation == 0


@pytest.mark.parametrize("edge", ["detail", "bulk"])
def test_version_api_retires_analysis_evals_and_preserves_direct_cascade(
    source, auth_client, edge
):
    entry, member = add_membership(source)
    # A span's version is independent of its trace's nullable version FK.
    independent_trace = Trace.objects.create(project=source.project)
    direct_span = ObservationSpan.objects.create(
        id=uuid.uuid4().hex[:16],
        project=source.project,
        trace=independent_trace,
        project_version=source.version,
        name="version-only span",
        observation_type="llm",
        start_time=timezone.now(),
    )
    other = Project.objects.create(
        name="Unaffected project",
        organization=source.project.organization,
        workspace=source.project.workspace,
        model_type=source.project.model_type,
        trace_type=source.project.trace_type,
    )
    other_trace = Trace.objects.create(project=other)
    other_task, _, _ = instant(other, timezone.now(), row_id=str(other_trace.id))
    _, other_report, _ = report(other, timezone.now())
    _, unrelated, unit = report(source.project, timezone.now(), unit="users")
    unit.metrics = {
        "source_trace_ids": [str(independent_trace.id)],
        "source_session_ids": [],
    }
    unit.save(update_fields=["metrics"])

    if edge == "detail":
        response = auth_client.delete(f"/tracer/project-version/{source.version.id}/")
        assert response.status_code == 204
    else:
        second_version = ProjectVersion.objects.create(
            project=source.project, name="Second run", version="v2"
        )
        second_trace = Trace.objects.create(
            project=source.project, project_version=second_version
        )
        completed, _, completed_row = instant(
            source.project, timezone.now(), row_id=str(second_trace.id)
        )
        EvalTask._base_manager.filter(pk=completed.pk).update(
            status=EvalTaskStatus.COMPLETED
        )
        ids = [str(second_version.id), str(source.version.id)]
        response = auth_client.post(
            "/tracer/project-version/delete_runs/", {"ids": ids}, format="json"
        )
        assert response.status_code == 200
        assert set(response.json()["result"]["deleted_ids"]) == set(ids)
        for obj in (second_version, second_trace, completed):
            obj.refresh_from_db()
            assert obj.deleted
        # Soft delete only: the completed run's row and answer stay.
        assert completed.status == EvalTaskStatus.DELETED
        kept = InstantEvalRow.objects.filter(task=completed)
        assert list(kept.values_list("pk", flat=True)) == [completed_row.pk]
        assert InstantEvalAnswer.objects.filter(task=completed).count() == 1
    assert_retired(source)
    for obj in (source.version, source.winner, direct_span, entry, member):
        obj.refresh_from_db()
        assert obj.deleted
    for obj in (independent_trace, other_trace, other_task, other_report, unrelated):
        obj.refresh_from_db()
        assert not obj.deleted
    other.refresh_from_db()
    assert other.analysis_source_generation == 0
    assert InstantEvalRow.objects.filter(task=other_task).exists()
    assert InstantEvalAnswer.objects.filter(task=other_task).exists()


def test_mixed_two_project_bulk_delete_fences_and_retires_each_project(
    source, auth_client
):
    """A single bulk delete spanning two projects acquires each project's fence
    and retires both projects' derived evaluation state without skipping either."""
    second_project = Project.objects.create(
        name="Second bulk-deleted project",
        organization=source.project.organization,
        workspace=source.project.workspace,
        model_type=source.project.model_type,
        trace_type=source.project.trace_type,
    )
    second_version = ProjectVersion.objects.create(
        project=second_project, name="Second project run", version="v1"
    )
    second_session = TraceSession.objects.create(project=second_project)
    second_trace = Trace.objects.create(
        project=second_project,
        project_version=second_version,
        session=second_session,
    )
    second_span = ObservationSpan.objects.create(
        id=uuid.uuid4().hex[:16],
        project=second_project,
        trace=second_trace,
        project_version=second_version,
        name="second-project span",
        observation_type="llm",
        start_time=timezone.now(),
    )
    second_task, second_run, second_row = instant(
        second_project, timezone.now(), row_id=str(second_trace.id)
    )
    second_task.filters = {RUN_MARKER: str(second_run.id)}
    second_task.save(update_fields=["filters"])
    second_config = source.config.__class__.objects.create(
        name="Second project eval",
        project=second_project,
        eval_template=source.config.eval_template,
    )
    second_task.evals.add(second_config)
    second_eval = _failing_eval(second_config, second_span, str(second_task.id))
    _, second_insight, second_unit = report(second_project, timezone.now())
    second_unit.unit_id = str(second_session.id)
    second_unit.save(update_fields=["unit_id"])
    second_source = SimpleNamespace(
        project=second_project,
        version=second_version,
        trace=second_trace,
        span=second_span,
        task=second_task,
        run=second_run,
        row=second_row,
        insight=second_insight,
        config=second_config,
    )

    untouched_project = Project.objects.create(
        name="Untouched third project",
        organization=source.project.organization,
        workspace=source.project.workspace,
        model_type=source.project.model_type,
        trace_type=source.project.trace_type,
    )
    untouched_trace = Trace.objects.create(project=untouched_project)
    untouched_task, _, _ = instant(
        untouched_project, timezone.now(), row_id=str(untouched_trace.id)
    )

    ids = [str(source.version.id), str(second_version.id)]
    response = auth_client.post(
        "/tracer/project-version/delete_runs/", {"ids": ids}, format="json"
    )
    assert response.status_code == 200
    assert set(response.json()["result"]["deleted_ids"]) == set(ids)

    # Both projects fenced and retired.
    assert_retired(source)
    assert_retired(second_source)
    for obj in (source.version, second_version, second_eval):
        obj.refresh_from_db()
        assert obj.deleted is True

    # Third unaffected project untouched.
    untouched_project.refresh_from_db()
    untouched_task.refresh_from_db()
    assert untouched_project.analysis_source_generation == 0
    assert untouched_task.deleted is False
    assert InstantEvalRow.objects.filter(task=untouched_task).exists()
    assert InstantEvalAnswer.objects.filter(task=untouched_task).exists()


@pytest.mark.parametrize("edge", ["trace", "version"])
@pytest.mark.parametrize("failure", ["sweep", "source"])
def test_failure_rolls_back_generation_retirement_and_tombstones(
    source, monkeypatch, edge, failure
):
    entry, member = add_membership(source)
    sweep = trace_view.soft_delete_eval_results
    forgotten = mock.Mock()
    paused = mock.Mock()
    monkeypatch.setattr("tfc.ee_gates.forget_analysis_evidence", forgotten)
    monkeypatch.setattr(
        "tracer.services.project_deletion._pause_eval_task_workflows", paused
    )

    def fail_after_sweep(results):
        sweep(results)
        raise RuntimeError("synthetic sweep failure")

    model = Trace if edge == "trace" else ProjectVersion
    table = connection.ops.quote_name(model._meta.db_table)

    def fail_after_source(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if sql.startswith(f"UPDATE {table}"):
            raise RuntimeError("synthetic source failure")
        return result

    if failure == "sweep":
        monkeypatch.setattr(trace_view, "soft_delete_eval_results", fail_after_sweep)
        with pytest.raises(RuntimeError, match="synthetic sweep failure"):
            delete_source(source, edge)
    else:
        with connection.execute_wrapper(fail_after_source):
            with pytest.raises(RuntimeError, match="synthetic source failure"):
                delete_source(source, edge)
    for obj in (
        source.trace,
        source.span,
        source.version,
        source.winner,
        source.task,
        source.insight,
        entry,
        member,
    ):
        obj.refresh_from_db()
        assert not obj.deleted
    source.project.refresh_from_db()
    source.run.refresh_from_db()
    assert source.project.analysis_source_generation == 0
    assert source.run.cancelled_at is None and source.run.answers_version == 0
    assert InstantEvalRow.objects.filter(task=source.task).exists()
    assert InstantEvalAnswer.objects.filter(task=source.task).exists()
    assert InsightUnit.objects.filter(run=source.insight).exists()
    assert InsightRun.objects.filter(pk=source.insight.pk).exists()
    forgotten.assert_not_called()
    paused.assert_not_called()


@pytest.mark.parametrize("edge", ["trace", "version"])
def test_annotation_database_error_is_contained_by_savepoint(source, edge):
    table = connection.ops.quote_name(TraceAnnotation._meta.db_table)
    failed = []

    def break_annotation(execute, sql, params, many, context):
        if sql.startswith(f"UPDATE {table}"):
            failed.append(True)
            # A real PostgreSQL error leaves the transaction unusable until the
            # annotation savepoint is rolled back; a Python exception would not.
            return execute("SELECT 1 / 0", None, False, context)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(break_annotation):
        delete_source(source, edge)
    assert failed == [True]
    assert_retired(source)
