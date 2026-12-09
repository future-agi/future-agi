"""A historical drain whose only undrained entries wait on an in-flight
upstream sleeps until the first one is due, instead of the finalize wait.

``finalize`` reports how long until the earliest waiting entry is due, but
only when every undrained entry is a pending entry that is not yet due; any
running or claimable entry leaves the drain to its usual handling.
"""

from datetime import timedelta

import pytest
from django.utils import timezone

from tracer.models.observation_span import EvalEntryStatus, EvalLogger

pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]


def _wait(entry, seconds):
    EvalLogger.objects.filter(id=entry.id).update(
        next_attempt_at=timezone.now() + timedelta(seconds=seconds)
    )


def _finalize(task):
    from tfc.temporal.eval_tasks.activities import _finalize_task_sync

    return _finalize_task_sync(str(task.id))


def test_only_waiting_entries_report_the_earliest_due_time(
    eval_task, make_pending_entries
):
    first, second = make_pending_entries(eval_task, 2)
    _wait(first, 40)
    _wait(second, 20)

    out = _finalize(eval_task)

    assert out["finalized"] is False
    assert 15 <= out["wait_seconds"] <= 20


@pytest.mark.parametrize("other", ["fresh", "due", "running"])
def test_other_undrained_work_reports_no_wait(eval_task, make_pending_entries, other):
    waiting, entry = make_pending_entries(eval_task, 2)
    _wait(waiting, 20)
    if other == "due":
        _wait(entry, -1)
    elif other == "running":
        EvalLogger.objects.filter(id=entry.id).update(status=EvalEntryStatus.RUNNING)

    out = _finalize(eval_task)

    assert out["finalized"] is False
    assert out["wait_seconds"] is None


def test_drained_task_reports_no_wait(eval_task, make_pending_entries):
    make_pending_entries(eval_task, 1, status=EvalEntryStatus.COMPLETED)

    out = _finalize(eval_task)

    assert out["finalized"] is True
    assert out["wait_seconds"] is None
