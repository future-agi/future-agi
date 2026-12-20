"""An Instant eval run whose last rows fail for good still finishes.

Under load an Ask run's last rows can keep failing (a ClickHouse read that
times out, a judge call that never returns) or wedge inside an attempt. Each
attempt is bounded by the run's own ceiling, the last one ends in the fail
path, and the drain finalizes with those rows errored, which Ask counts as
answers Jev couldn't give. These run the real workflow loop against the real
claim, fail and finalize writes, with the evaluation and Temporal faked.
"""

from dataclasses import asdict
from datetime import timedelta
from types import SimpleNamespace

import pytest
from asgiref.sync import async_to_sync, sync_to_async
from temporalio.exceptions import ActivityError, ApplicationError, TimeoutType
from temporalio.exceptions import TimeoutError as ActivityTimeoutError

from tfc.temporal.eval_tasks import activities, client, workflows
from tfc.temporal.eval_tasks.types import EvalTaskWorkflowInput
from tracer.models.eval_task import EvalTask, EvalTaskStatus
from tracer.models.observation_span import EvalEntryStatus, EvalLogger


def _activity_error(cause: BaseException) -> ActivityError:
    exc = ActivityError(
        "run failed",
        scheduled_event_id=1,
        started_event_id=2,
        identity="worker",
        activity_type="run_eval_entry_activity",
        activity_id="entry",
        retry_state=None,
    )
    exc.__cause__ = cause
    return exc


def _unreadable() -> ActivityError:
    """What the workflow sees once every attempt failed to read the row."""
    return _activity_error(
        ApplicationError(
            "Evaluation span telemetry could not be loaded from ClickHouse.",
            type="EvalTelemetryReadError",
        )
    )


def _wedged() -> ActivityError:
    """What the workflow sees once the last attempt outlived its ceiling."""
    return _activity_error(
        ActivityTimeoutError(
            "activity StartToClose timeout",
            type=TimeoutType.START_TO_CLOSE,
            last_heartbeat_details=[],
        )
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("failure", [_unreadable, _wedged], ids=["fails", "wedges"])
def test_a_run_whose_last_rows_fail_for_good_finishes_with_them_errored(
    monkeypatch, eval_task, make_pending_entries, failure
):
    entries = make_pending_entries(eval_task, 5)
    task_id = str(eval_task.id)
    # The last rows claimed are the ones that never answer.
    bad = {str(e.id) for e in entries[3:]}
    ceilings = []

    class Hop(BaseException):
        pass

    def complete(entry_id):
        EvalLogger.objects.filter(id=entry_id).update(
            status=EvalEntryStatus.COMPLETED, config_hash="0" * 64, error=False
        )

    async def nothing(*args, **kwargs):
        return None

    async def execute(name, arg, **kwargs):
        if name == "run_eval_entry_activity":
            ceilings.append(kwargs["start_to_close_timeout"])
            if arg.entry_id in bad:
                raise failure()
            await sync_to_async(complete)(arg.entry_id)
            return {"entry_id": arg.entry_id, "status": "completed"}
        if name == "fail_eval_entry_activity":
            return await sync_to_async(activities._fail_entry_sync)(arg.entry_id)
        if name == "claim_eval_batch_activity":
            return await sync_to_async(activities._claim_batch_sync)(
                arg.task_id, arg.n
            )
        if name == "get_eval_task_state_activity":
            return await sync_to_async(activities._get_task_state_sync)(arg.task_id)
        if name == "finalize_eval_task_activity":
            return await sync_to_async(activities._finalize_task_sync)(arg.task_id)
        raise AssertionError(name)

    def hop(arg):
        raise Hop(arg)

    monkeypatch.setattr(workflows, "_apply_labels", nothing)
    monkeypatch.setattr(workflows, "_set_status", lambda *args: None)
    monkeypatch.setattr(workflows, "_should_continue_as_new", lambda *args: True)
    monkeypatch.setattr(workflows.workflow, "execute_activity", execute)
    monkeypatch.setattr(workflows.workflow, "patched", lambda *args: True)
    monkeypatch.setattr(workflows.workflow, "continue_as_new", hop)

    state = EvalTaskWorkflowInput(
        task_id=task_id,
        already_reconciled=True,
        batch_size=3,
        max_concurrent=3,
        heartbeat_s=client.INSTANT_HEARTBEAT_S,
        run_entry_timeout_s=client.INSTANT_RUN_ENTRY_TIMEOUT_S,
    )
    result = None
    for _hop in range(5):
        try:
            result = async_to_sync(workflows.HistoricalEvalTaskWorkflow()._run)(state)
            break
        except Hop as captured:
            # Round-trip like Temporal's JSON dataclass converter.
            state = EvalTaskWorkflowInput(**asdict(captured.args[0]))
            # Every hop keeps the run's own ceiling.
            assert state.run_entry_timeout_s == client.INSTANT_RUN_ENTRY_TIMEOUT_S

    assert result is not None and result.status == "completed"
    assert result.processed == 5
    statuses = sorted(
        EvalLogger.objects.filter(eval_task_id=task_id).values_list(
            "status", flat=True
        )
    )
    expected = [EvalEntryStatus.COMPLETED] * 3 + [EvalEntryStatus.ERRORED] * 2
    assert statuses == sorted(expected)
    errored = EvalLogger.objects.filter(
        eval_task_id=task_id, status=EvalEntryStatus.ERRORED
    )
    assert {str(e.id) for e in errored} == bad
    assert all(e.error for e in errored)
    assert EvalTask.objects.get(id=task_id).status == EvalTaskStatus.COMPLETED
    # Every attempt ran under the Instant ceiling, not the half-hour default.
    assert set(ceilings) == {timedelta(seconds=client.INSTANT_RUN_ENTRY_TIMEOUT_S)}


def test_a_wedged_last_attempt_is_failed_not_given_back(monkeypatch):
    """An attempt that outlived its ceiling is a failed answer: only a worker
    that stopped heartbeating gets its entry back to pending."""
    calls = []

    async def execute(name, arg, **kwargs):
        calls.append((name, arg.entry_id, kwargs.get("start_to_close_timeout")))
        if name == "run_eval_entry_activity" and arg.entry_id == "last":
            raise _wedged()
        return {"entry_id": arg.entry_id, "status": "completed"}

    monkeypatch.setattr(workflows.workflow, "execute_activity", execute)
    monkeypatch.setattr(workflows.workflow, "patched", lambda *args: True)
    ceiling = timedelta(seconds=client.INSTANT_RUN_ENTRY_TIMEOUT_S)

    skipped = async_to_sync(workflows._drain_batch)(
        ["first", "last"], 2, lost=set(), run_entry_timeout=ceiling
    )

    assert skipped == []
    assert ("fail_eval_entry_activity", "last") in [(n, e) for n, e, _ in calls]
    assert ("requeue_lost_eval_entry_activity", "last") not in [
        (n, e) for n, e, _ in calls
    ]
    runs = [t for n, _, t in calls if n == "run_eval_entry_activity"]
    assert runs == [ceiling, ceiling]


def test_a_run_without_its_own_ceiling_keeps_the_default(monkeypatch):
    seen = []

    async def execute(name, arg, **kwargs):
        seen.append(kwargs["start_to_close_timeout"])
        return {"entry_id": arg.entry_id, "status": "completed"}

    monkeypatch.setattr(workflows.workflow, "execute_activity", execute)
    async_to_sync(workflows._drain_batch)(["one"], 1)
    assert seen == [workflows._RUN_ENTRY_TIMEOUT]


class _Evals:
    def __init__(self, configs):
        self._configs = configs

    def using(self, alias):
        return self

    def values_list(self, field, flat=False):
        return list(self._configs)


def test_instant_runs_are_sized_with_their_own_ceiling():
    task = SimpleNamespace(
        id="task",
        spans_limit=500,
        evals=_Evals([{"instant_eval": {"question": "Resolved?"}}]),
    )
    sizing = client._instant_sizing(task)
    assert sizing["run_entry_timeout_s"] == client.INSTANT_RUN_ENTRY_TIMEOUT_S
    assert sizing["heartbeat_s"] == client.INSTANT_HEARTBEAT_S
    # Under every bound an answer has: the judge's 90 s and a 30 s read.
    assert client.INSTANT_RUN_ENTRY_TIMEOUT_S >= 90 + 30
    ceiling = timedelta(seconds=client.INSTANT_RUN_ENTRY_TIMEOUT_S)
    assert ceiling < workflows._RUN_ENTRY_TIMEOUT
    # A regular task keeps the regular sizing.
    regular = SimpleNamespace(id="task", spans_limit=500, evals=_Evals([{}]))
    assert client._instant_sizing(regular) == {}
