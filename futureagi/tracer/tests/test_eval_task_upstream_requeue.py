"""A chained eval-task entry whose upstream entry is still in flight waits.

The entry goes back to PENDING with a ``next_attempt_at`` that backs off
exponentially from 5 s, capped at 5 min, and charges nothing. The claim skips
it until that time, so fresh rows are never stuck behind it. Once the upstream
completes it runs and is billed once; after a bounded wait it is skipped with
the existing upstream code.
"""

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from tracer.models.eval_task import EvalTask, EvalTaskCost
from tracer.models.observation_span import EvalEntryStatus, EvalLogger, EvalTargetType
from tracer.models.trace import Trace
from tracer.services.eval_tasks.entries import claim_pending_batch
from tracer.services.eval_tasks.run_entry import run_entry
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

UPSTREAM_MISSING = "upstream result missing"


class Clock:
    def __init__(self):
        self.now = timezone.now().replace(microsecond=0)

    def __call__(self):
        return self.now

    def advance(self, **kwargs):
        self.now += timedelta(**kwargs)


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr("django.utils.timezone.now", clock)
    return clock


@pytest.fixture
def chained(target, custom_eval_config):
    """The span entry of a task gated on an upstream task's result for the
    same span, with the upstream entry still running."""
    upstream_task_id = str(uuid.uuid4())
    EvalTask.objects.filter(id=target.task_id).update(
        run_condition={
            "task_id": upstream_task_id,
            "eval_config_id": str(custom_eval_config.id),
            "operator": "eq",
            "value": True,
        }
    )
    entry = target.entry
    upstream = _make_entry(
        target_type=EvalTargetType.SPAN,
        observation_span_id=entry.observation_span_id,
        trace_id=entry.trace_id,
        custom_eval_config=custom_eval_config,
        eval_task_id=upstream_task_id,
        status=EvalEntryStatus.RUNNING,
    )
    target.upstream = upstream
    return target


def _claim_again(target, clock):
    """Wait until the entry is due and claim it, as the drain does."""
    entry = EvalLogger.objects.get(id=target.entry.id)
    assert entry.status == EvalEntryStatus.PENDING
    task = EvalTask.objects.get(id=target.task_id)
    if entry.next_attempt_at > clock.now:
        assert claim_pending_batch(task, 10) == []
        clock.now = entry.next_attempt_at
    claimed = claim_pending_batch(task, 10)
    assert [row.id for row in claimed] == [entry.id]
    return claimed[0]


def _assert_nothing_charged(target, stub_run_eval, charges, usage_events):
    assert stub_run_eval.requests == []
    assert charges == []
    assert usage_events == []
    assert not EvalTaskCost.objects.filter(task_id=target.task_id).exists()


@pytest.mark.parametrize("target", ["span"], indirect=True)
@pytest.mark.parametrize("upstream_status", ["running", "pending"])
def test_in_flight_upstream_requeues_without_failing_or_charging(
    chained, clock, paid_execution, stub_run_eval, charges, usage_events, upstream_status
):
    EvalLogger.objects.filter(id=chained.upstream.id).update(status=upstream_status)

    assert run_entry(chained.entry) == EvalEntryStatus.PENDING

    entry = EvalLogger.objects.get(id=chained.entry.id)
    assert entry.status == EvalEntryStatus.PENDING
    assert entry.next_attempt_at == clock.now + timedelta(seconds=5)
    assert not entry.error
    assert entry.skipped_reason is None
    _assert_nothing_charged(chained, stub_run_eval, charges, usage_events)


@pytest.mark.parametrize("target", ["span"], indirect=True)
def test_backoff_doubles_from_five_seconds_and_caps_at_five_minutes(
    chained, clock, paid_execution, stub_run_eval, charges, usage_events
):
    delays = []
    run_entry(chained.entry)
    for _ in range(8):
        entry = EvalLogger.objects.get(id=chained.entry.id)
        delays.append((entry.next_attempt_at - clock.now).total_seconds())
        run_entry(_claim_again(chained, clock))

    assert delays == [5, 10, 20, 40, 80, 160, 300, 300]
    _assert_nothing_charged(chained, stub_run_eval, charges, usage_events)


def test_claim_skips_a_requeued_row_until_it_is_due(eval_task, custom_eval_config, clock):
    trace = Trace.objects.create(project=eval_task.project, name="t")

    def entry(n, **kwargs):
        clock.advance(seconds=1)
        return _make_entry(
            target_type=EvalTargetType.SPAN,
            observation_span_id=f"span-{n}",
            trace=trace,
            custom_eval_config=custom_eval_config,
            eval_task_id=str(eval_task.id),
            status=EvalEntryStatus.PENDING,
            **kwargs,
        )

    # The oldest row is waiting on its upstream; three fresh rows came later.
    waiting = entry(0, next_attempt_at=clock.now + timedelta(seconds=60))
    clock.advance(seconds=1)
    fresh = [entry(n) for n in (1, 2, 3)]

    first = claim_pending_batch(eval_task, 3)
    assert [row.id for row in first] == [row.id for row in fresh]
    assert claim_pending_batch(eval_task, 3) == []
    assert EvalLogger.objects.get(id=waiting.id).status == EvalEntryStatus.PENDING

    clock.advance(seconds=60)
    assert [row.id for row in claim_pending_batch(eval_task, 3)] == [waiting.id]


def test_fresh_rows_are_claimed_before_a_due_requeued_row(
    eval_task, custom_eval_config, clock
):
    trace = Trace.objects.create(project=eval_task.project, name="t")
    def entry(n):
        clock.advance(seconds=1)
        return _make_entry(
            target_type=EvalTargetType.SPAN,
            observation_span_id=f"span-{n}",
            trace=trace,
            custom_eval_config=custom_eval_config,
            eval_task_id=str(eval_task.id),
            status=EvalEntryStatus.PENDING,
            next_attempt_at=clock.now if n == 0 else None,
        )

    rows = [entry(n) for n in range(3)]

    claimed = claim_pending_batch(eval_task, 3)
    assert [row.id for row in claimed] == [rows[1].id, rows[2].id, rows[0].id]


@pytest.mark.parametrize("target", ["span"], indirect=True)
def test_requeued_entry_runs_and_is_billed_once_after_upstream_completes(
    chained, clock, paid_execution, stub_run_eval, charges, usage_events
):
    assert run_entry(chained.entry) == EvalEntryStatus.PENDING
    _assert_nothing_charged(chained, stub_run_eval, charges, usage_events)

    EvalLogger.objects.filter(id=chained.upstream.id).update(
        status=EvalEntryStatus.COMPLETED, output_bool=True
    )
    claimed = _claim_again(chained, clock)
    assert run_entry(claimed) == EvalEntryStatus.COMPLETED
    # A late duplicate run of the same claim changes nothing.
    assert run_entry(claimed) == "reclaimed"

    entry = EvalLogger.objects.get(id=chained.entry.id)
    assert entry.status == EvalEntryStatus.COMPLETED
    assert len(stub_run_eval.requests) == 1
    assert len(charges) == 1
    assert len(usage_events) == 1
    assert EvalTaskCost.objects.filter(task_id=chained.task_id).count() == 1


@pytest.mark.parametrize("target", ["span"], indirect=True)
def test_wait_beyond_the_bound_skips_with_the_upstream_code(
    chained, clock, paid_execution, stub_run_eval, charges, usage_events
):
    started = clock.now
    status = run_entry(chained.entry)
    while status == EvalEntryStatus.PENDING:
        assert clock.now - started < timedelta(minutes=30)
        status = run_entry(_claim_again(chained, clock))

    assert status == EvalEntryStatus.SKIPPED
    assert clock.now - started >= timedelta(minutes=30)
    assert clock.now - started < timedelta(minutes=36)
    entry = EvalLogger.objects.get(id=chained.entry.id)
    assert entry.status == EvalEntryStatus.SKIPPED
    assert entry.skipped_reason == UPSTREAM_MISSING
    assert not entry.error
    _assert_nothing_charged(chained, stub_run_eval, charges, usage_events)
