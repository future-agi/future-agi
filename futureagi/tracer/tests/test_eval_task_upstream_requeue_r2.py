"""Round 2 of the chained-entry requeue.

* The partial index over pending entries is in the claim's order, so the
  claim can read it instead of sorting the task's pending set.
* The bound on waiting for an in-flight upstream counts only the time the
  entry spent waiting while the task ran: a pause, or a reaper requeue after
  a lost worker, does not use it up.
* The wait state survives the unfenced output_metadata writers (trace filter
  witnesses, sampling selection), and a requeue does not overwrite what they
  wrote.
"""

import importlib
from datetime import timedelta

import pytest
from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import connection

from tracer.models.eval_task import EvalTask, EvalTaskStatus
from tracer.models.observation_span import EvalEntryStatus, EvalLogger
from tracer.services.eval_tasks import gates
from tracer.services.eval_tasks.entries import claim_pending_batch
from tracer.services.eval_tasks.reaper import reap_stale_running
from tracer.services.eval_tasks.run_entry import run_entry
from tracer.tests.test_eval_task_upstream_requeue import (  # noqa: F401 (fixtures)
    UPSTREAM_MISSING,
    _assert_nothing_charged,
    _claim_again,
    chained,
    clock,
)
from tracer.tests.test_run_entry_usage_check import (  # noqa: F401 (fixtures)
    _make_entry,
    charges,
    paid_execution,
    target,
    timeline,
    usage,
    usage_events,
)

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

MIGRATION = "tracer.migrations.0148_evallogger_next_attempt_at"


def _pending_due_index():
    migration = importlib.import_module(MIGRATION).Migration
    assert migration.atomic is False
    [op] = [
        op for op in migration.operations if isinstance(op, AddIndexConcurrently)
    ]
    return op.index


def _index_columns(index):
    with connection.schema_editor(collect_sql=True) as editor:
        sql = str(index.create_sql(EvalLogger, editor, concurrently=True))
    return sql, sql[sql.index("(") + 1 : sql.index(")")]


def test_the_pending_index_is_in_the_claim_order():
    index = _pending_due_index()
    sql, columns = _index_columns(index)

    assert index.name == "eval_log_pending_due_idx"
    assert [part.strip() for part in columns.split(",")] == [
        '"eval_task_id"',
        '"next_attempt_at" ASC NULLS FIRST',
        '"created_at"',
        '"id"',
    ]
    assert "WHERE" in sql and "pending" in sql


def test_the_claim_orders_by_the_index_columns(eval_task):
    queries = []
    with connection.execute_wrapper(
        lambda execute, sql, params, many, context: queries.append(sql)
        or execute(sql, params, many, context)
    ):
        claim_pending_batch(eval_task, 5)

    [claim] = [q for q in queries if "FOR UPDATE" in q]
    order = claim[claim.index("ORDER BY") + len("ORDER BY") :]
    order = order[: order.index("LIMIT")]
    table = f'"{EvalLogger._meta.db_table}".'
    assert [part.strip() for part in order.replace(table, "").split(",")] == [
        '"next_attempt_at" ASC NULLS FIRST',
        '"created_at" ASC',
        '"id" ASC',
    ]


def test_the_model_declares_the_migrated_index():
    [declared] = [
        index
        for index in EvalLogger._meta.indexes
        if index.name == "eval_log_pending_due_idx"
    ]
    assert declared.deconstruct() == _pending_due_index().deconstruct()


def _wait_once(chained, clock):
    assert run_entry(chained.entry) == EvalEntryStatus.PENDING
    return EvalLogger.objects.get(id=chained.entry.id).next_attempt_at


def _drain_until_done(chained, clock):
    status = EvalEntryStatus.PENDING
    while status == EvalEntryStatus.PENDING:
        status = run_entry(_claim_again(chained, clock))
    return status


@pytest.mark.parametrize("target", ["span"], indirect=True)
def test_a_pause_longer_than_the_bound_does_not_skip_on_resume(
    chained, clock, paid_execution, stub_run_eval, charges, usage_events
):
    _wait_once(chained, clock)
    task = EvalTask.objects.get(id=chained.task_id)
    previous = task.status
    EvalTask.objects.filter(id=task.id).update(status=EvalTaskStatus.PAUSED)
    clock.advance(minutes=45)
    EvalTask.objects.filter(id=task.id).update(status=previous)
    resumed = clock.now

    claimed = _claim_again(chained, clock)
    assert run_entry(claimed) == EvalEntryStatus.PENDING
    entry = EvalLogger.objects.get(id=chained.entry.id)
    assert entry.skipped_reason is None
    # The next wait carries on the backoff (the second wait is 10 s).
    assert entry.next_attempt_at == clock.now + timedelta(seconds=10)

    assert _drain_until_done(chained, clock) == EvalEntryStatus.SKIPPED
    # Only the 5 s before the pause counted toward the 30 min bound.
    assert clock.now - resumed >= gates.UPSTREAM_MAX_WAIT - timedelta(seconds=5)
    entry = EvalLogger.objects.get(id=chained.entry.id)
    assert entry.skipped_reason == UPSTREAM_MISSING
    _assert_nothing_charged(chained, stub_run_eval, charges, usage_events)


@pytest.mark.parametrize("target", ["span"], indirect=True)
def test_a_reaper_requeue_does_not_use_up_the_wait(
    chained, clock, paid_execution, stub_run_eval, charges, usage_events
):
    _wait_once(chained, clock)
    # The next claim's worker is lost; the reaper hands the entry back long
    # after the bound would have passed on the wall clock.
    _claim_again(chained, clock)
    clock.advance(minutes=95)
    task = EvalTask.objects.get(id=chained.task_id)
    assert reap_stale_running(task, older_than_seconds=600, max_attempts=3) == (1, 0)

    task = EvalTask.objects.get(id=chained.task_id)
    [claimed] = claim_pending_batch(task, 10)
    assert run_entry(claimed) == EvalEntryStatus.PENDING
    entry = EvalLogger.objects.get(id=chained.entry.id)
    assert entry.skipped_reason is None
    _assert_nothing_charged(chained, stub_run_eval, charges, usage_events)


@pytest.mark.parametrize("target", ["span"], indirect=True)
def test_a_concurrent_witness_write_keeps_the_wait_state(
    chained, clock, paid_execution, stub_run_eval, charges, usage_events
):
    _wait_once(chained, clock)
    # A trace-witness / sampling writer reads the waiting (PENDING) entry...
    stale = EvalLogger.objects.get(id=chained.entry.id)
    # ...the entry is claimed and waits a second time meanwhile...
    assert run_entry(_claim_again(chained, clock)) == EvalEntryStatus.PENDING
    # ...and the writer then lands its selection from the stale copy, with
    # the same bulk_update the writers use.
    metadata = dict(stale.output_metadata or {})
    metadata["_task_selection"] = {"filter_witnesses": [{"filter_ordinal": 0}]}
    stale.output_metadata = metadata
    EvalLogger.objects.bulk_update([stale], ["output_metadata"])

    # The third wait backs off 20 s: two waits are still on record.
    assert run_entry(_claim_again(chained, clock)) == EvalEntryStatus.PENDING
    entry = EvalLogger.objects.get(id=chained.entry.id)
    assert entry.next_attempt_at == clock.now + timedelta(seconds=20)
    assert entry.output_metadata["_task_selection"] == metadata["_task_selection"]


@pytest.mark.parametrize("target", ["span"], indirect=True)
def test_a_requeue_keeps_a_selection_written_while_it_ran(
    chained, clock, monkeypatch, paid_execution, stub_run_eval, charges, usage_events
):
    selection = {"filter_witnesses": [{"filter_ordinal": 0}]}
    gate = gates.upstream_gate

    def writer_lands_mid_run(task, entry, **kwargs):
        # An unfenced writer that read the entry before this claim lands its
        # output_metadata after the run read the entry.
        current = EvalLogger.objects.get(id=entry.id)
        current.output_metadata = {
            **(current.output_metadata or {}),
            "_task_selection": selection,
        }
        EvalLogger.objects.bulk_update([current], ["output_metadata"])
        return gate(task, entry, **kwargs)

    monkeypatch.setattr(gates, "upstream_gate", writer_lands_mid_run)

    assert run_entry(chained.entry) == EvalEntryStatus.PENDING
    entry = EvalLogger.objects.get(id=chained.entry.id)
    assert entry.output_metadata["_task_selection"] == selection


@pytest.mark.parametrize("target", ["span"], indirect=True)
def test_a_pause_in_the_last_backoff_does_not_skip_on_resume(
    chained, clock, paid_execution, stub_run_eval, charges, usage_events
):
    started = clock.now
    status = run_entry(chained.entry)
    while True:
        entry = EvalLogger.objects.get(id=chained.entry.id)
        if entry.next_attempt_at - started >= gates.UPSTREAM_MAX_WAIT:
            break  # The next claim, at its due time, would end the wait.
        status = run_entry(_claim_again(chained, clock))
        assert status == EvalEntryStatus.PENDING

    # The task is paused for an hour inside that last backoff.
    clock.now = entry.next_attempt_at + timedelta(hours=1)
    task = EvalTask.objects.get(id=chained.task_id)
    [claimed] = claim_pending_batch(task, 10)
    assert run_entry(claimed) == EvalEntryStatus.PENDING
    assert EvalLogger.objects.get(id=chained.entry.id).skipped_reason is None

    # It waits once more, then the bound ends the wait.
    assert run_entry(_claim_again(chained, clock)) == EvalEntryStatus.SKIPPED
    entry = EvalLogger.objects.get(id=chained.entry.id)
    assert entry.skipped_reason == UPSTREAM_MISSING
    _assert_nothing_charged(chained, stub_run_eval, charges, usage_events)
