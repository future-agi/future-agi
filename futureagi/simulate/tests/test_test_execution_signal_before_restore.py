"""
TestExecutionWorkflow counts child signals that land in a continued run's
first task.

Signals are applied before the run method's body, so the checkpoint counters
must be added to what the signals already counted. Assigning them dropped the
signal, the run never reached its totals and kept ticking until cancelled.
"""

import asyncio
import json
import uuid

import pytest
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

from simulate.temporal.constants import QUEUE_L, QUEUE_S
from simulate.temporal.signals import SIGNAL_CALL_ANALYZING, SIGNAL_CALL_COMPLETED
from simulate.temporal.types import test_execution as te_types
from simulate.temporal.workflows import test_execution_workflow as tew
from simulate.tests.test_test_execution_continue_as_new import FakeActivities


def _input(state: te_types.TestExecutionState) -> te_types.TestExecutionInput:
    return te_types.TestExecutionInput(
        test_execution_id=str(uuid.uuid4()),
        run_test_id=str(uuid.uuid4()),
        org_id="org-1",
        state=state,
    )


def _checkpoint(**fields) -> te_types.TestExecutionState:
    return te_types.TestExecutionState(
        status="RUNNING",
        launched_calls=fields["total_calls"],
        workspace_id="workspace-w",
        pending_call_ids=[],
        **fields,
    )


def _patch_ids(history) -> set[str]:
    """The patch ids the run recorded as markers."""
    ids = set()
    for event in history.events:
        attrs = event.marker_recorded_event_attributes
        if attrs.marker_name != "core_patch":
            continue
        # A missing map key reads as an empty entry instead of raising, so a
        # wrong key would silently find no patches.
        assert "patch-data" in attrs.details, sorted(attrs.details)
        for payload in attrs.details["patch-data"].payloads:
            ids.add(json.loads(payload.data)["id"])
    return ids


async def _history_after_first_tick(handle, acts):
    """History of a run that is waiting in its first progress tick. Time is not
    skipped while nobody awaits the result, so the run stays parked there."""

    async def poll():
        while True:
            history = await handle.fetch_history()
            parked = any(
                e.HasField("timer_started_event_attributes") for e in history.events
            )
            if acts.tick_run_ids and parked:
                return history
            await asyncio.sleep(0.2)

    return await asyncio.wait_for(poll(), timeout=60)


async def _run_with_signals_queued(
    options, workflow_input, signals, *, fetch_history=False, stop_at_tick=False
):
    """Start the workflow, deliver the signals, and only then start the
    workers, so every signal is in the history of the first task.

    With stop_at_tick the run is not finished: the history ends at its first
    tick, where the loop condition decides what the replay sees next."""
    acts = FakeActivities([])
    workflow_id = f"test-execution-{uuid.uuid4()}"
    async with await WorkflowEnvironment.start_time_skipping(**options) as env:
        handle = await env.client.start_workflow(
            tew.TestExecutionWorkflow.run,
            workflow_input,
            id=workflow_id,
            task_queue=QUEUE_L,
        )
        for name, payload in signals:
            await handle.signal(name, payload)
        async with (
            Worker(
                env.client,
                task_queue=QUEUE_L,
                workflows=[tew.TestExecutionWorkflow],
                activities=acts.queue_l(),
                workflow_runner=UnsandboxedWorkflowRunner(),
            ),
            Worker(env.client, task_queue=QUEUE_S, activities=acts.queue_s()),
        ):
            if stop_at_tick:
                history = await _history_after_first_tick(handle, acts)
                return None, acts, history
            result = await asyncio.wait_for(handle.result(), timeout=60)
        history = await handle.fetch_history() if fetch_history else None
    return result, acts, history


@pytest.mark.asyncio
async def test_signals_in_the_first_task_are_added_to_the_checkpoint(
    temporal_test_server_options,
):
    # One call is done, one is still running; its two signals arrive while
    # the parent is between runs.
    state = _checkpoint(
        total_calls=2, completed_calls=1, failed_calls=0, analyzing_calls=1
    )
    signals = [
        (SIGNAL_CALL_ANALYZING, te_types.CallAnalyzingSignal(call_id="call-2")),
        (
            SIGNAL_CALL_COMPLETED,
            te_types.CallCompletedSignal(
                call_id="call-2", status="COMPLETED", failed=False
            ),
        ),
    ]

    result, acts, _ = await _run_with_signals_queued(
        temporal_test_server_options, _input(state), signals
    )

    assert result.status == tew.TestExecutionModel.ExecutionStatus.COMPLETED
    assert result.completed_calls == 2
    assert result.failed_calls == 0
    assert [f.completed_calls for f in acts.finalized] == [2]


@pytest.mark.asyncio
async def test_a_failed_signal_in_the_first_task_is_added_to_the_checkpoint(
    temporal_test_server_options,
):
    state = _checkpoint(
        total_calls=2, completed_calls=1, failed_calls=0, analyzing_calls=1
    )
    signals = [
        (
            SIGNAL_CALL_COMPLETED,
            te_types.CallCompletedSignal(
                call_id="call-2", status="FAILED", failed=True
            ),
        ),
    ]

    result, acts, _ = await _run_with_signals_queued(
        temporal_test_server_options, _input(state), signals
    )

    assert result.status == tew.TestExecutionModel.ExecutionStatus.COMPLETED
    assert result.completed_calls == 1
    assert result.failed_calls == 1
    assert [f.failed_calls for f in acts.finalized] == [1]


@pytest.mark.asyncio
async def test_a_run_recorded_before_the_patch_replays_unchanged(
    temporal_test_server_options, monkeypatch
):
    """A continued run recorded without the patch marker keeps the old
    assignment of the checkpoint counters on replay.

    The signal is queued, so the old run drops it and ticks; adding the
    counters would finish the run instead, which the history cannot match."""
    state = _checkpoint(
        total_calls=2, completed_calls=1, failed_calls=0, analyzing_calls=2
    )
    signals = [
        (
            SIGNAL_CALL_COMPLETED,
            te_types.CallCompletedSignal(
                call_id="call-2", status="COMPLETED", failed=False
            ),
        ),
    ]

    real_patched = tew.workflow.patched
    with monkeypatch.context() as m:
        # Only the new patch is off; the others record their markers as usual.
        m.setattr(
            tew.workflow,
            "patched",
            lambda patch_id: (
                False
                if patch_id == tew.ADD_CHECKPOINT_COUNTS_PATCH
                else real_patched(patch_id)
            ),
        )
        _result, _acts, history = await _run_with_signals_queued(
            temporal_test_server_options, _input(state), signals, stop_at_tick=True
        )

    assert tew.ADD_CHECKPOINT_COUNTS_PATCH not in _patch_ids(history)
    assert tew.RESUME_FROM_PENDING_LIST_PATCH in _patch_ids(history)
    replayer = Replayer(
        workflows=[tew.TestExecutionWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
    )
    replay = await replayer.replay_workflow(history, raise_on_replay_failure=False)
    assert replay.replay_failure is None

    # Control: with only the new patch forced on, the same history must not
    # replay, so the check above can fail. The other patches go through the SDK
    # so their recorded markers still match.
    with monkeypatch.context() as m:
        m.setattr(
            tew.workflow,
            "patched",
            lambda patch_id: (
                True
                if patch_id == tew.ADD_CHECKPOINT_COUNTS_PATCH
                else real_patched(patch_id)
            ),
        )
        forced = await replayer.replay_workflow(history, raise_on_replay_failure=False)
    assert forced.replay_failure is not None


@pytest.mark.asyncio
async def test_a_new_continued_run_records_the_patch_marker(
    temporal_test_server_options,
):
    state = _checkpoint(
        total_calls=1, completed_calls=1, failed_calls=0, analyzing_calls=1
    )

    result, _acts, history = await _run_with_signals_queued(
        temporal_test_server_options, _input(state), [], fetch_history=True
    )

    assert result.completed_calls == 1
    assert tew.ADD_CHECKPOINT_COUNTS_PATCH in _patch_ids(history)
