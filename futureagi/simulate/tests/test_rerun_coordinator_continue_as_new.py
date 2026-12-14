"""
RerunCoordinatorWorkflow across continue-as-new.

Waiting calls keep their own eval_only flag when the coordinator restarts, and
merge_calls / call_completed signals applied in a continued run's first task
(before the run body) are kept instead of being overwritten by the checkpoint.

These tests run the real workflow on a time-skipping server with fake
activities and a fake CallExecutionWorkflow that records its input, sleeps,
then signals the coordinator like the real one does.
"""

import asyncio
import sys
import types
import uuid
from datetime import timedelta

import pytest
from temporalio import activity, workflow
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

from simulate.temporal.constants import QUEUE_L
from simulate.temporal.signals import SIGNAL_CALL_COMPLETED
from simulate.temporal.types.activities import FinalizeInput
from simulate.temporal.types.call_execution import CallExecutionInput
from simulate.temporal.types.rerun import (
    CancelRerunCallsInput,
    FinalizeRerunInput,
    MergeCallsSignal,
    RerunCoordinatorInput,
    RerunCoordinatorState,
)
from simulate.temporal.types.test_execution import CallCompletedSignal
from simulate.temporal.workflows import rerun_coordinator_workflow as rcw

CALL_WORKFLOW_MODULE = "ee.voice.temporal.workflows.call_execution_workflow"

CHILD_SLEEP = timedelta(seconds=455)

# call_id -> eval_only flags the children were started with
_child_inputs: dict[str, list[bool]] = {}


@workflow.defn(name="CallExecutionWorkflow")
class FakeCallExecutionWorkflow:
    @workflow.run
    async def run(self, input: CallExecutionInput) -> None:
        _child_inputs.setdefault(input.call_id, []).append(input.eval_only)
        await workflow.sleep(CHILD_SLEEP)
        parent = workflow.get_external_workflow_handle(input.test_workflow_id)
        await parent.signal(
            SIGNAL_CALL_COMPLETED,
            CallCompletedSignal(
                call_id=input.call_id, status="COMPLETED", failed=False
            ),
        )


class FakeActivities:
    @activity.defn(name="finalize_rerun_execution")
    async def finalize_rerun(self, _input: FinalizeRerunInput) -> None:
        return None

    @activity.defn(name="cancel_rerun_calls")
    async def cancel_calls(self, _input: CancelRerunCallsInput) -> None:
        return None

    @activity.defn(name="finalize_test_execution")
    async def finalize(self, _input: FinalizeInput) -> None:
        return None

    def queue_l(self):
        return [self.finalize_rerun, self.cancel_calls, self.finalize]


@pytest.fixture
def fake_call_workflow(monkeypatch):
    """Stand in for the EE CallExecutionWorkflow (CI may run without EE)."""
    module = types.ModuleType(CALL_WORKFLOW_MODULE)
    module.CallExecutionWorkflow = FakeCallExecutionWorkflow
    monkeypatch.setitem(sys.modules, CALL_WORKFLOW_MODULE, module)
    _child_inputs.clear()
    yield
    _child_inputs.clear()


def _input(
    call_ids,
    *,
    eval_only=False,
    state=None,
    all_call_ids=None,
    call_eval_only=None,
):
    return RerunCoordinatorInput(
        test_execution_id=str(uuid.uuid4()),
        call_execution_ids=list(call_ids),
        org_id="org-1",
        workspace_id="workspace-w",
        rerun_id="rerun-1",
        eval_only=eval_only,
        state=state,
        all_call_ids=all_call_ids,
        call_eval_only=call_eval_only,
    )


async def _run(
    options,
    workflow_input,
    *,
    start_signal=None,
    start_signal_args=(),
    later_signals=(),
    fetch_history=False,
):
    """Run the coordinator to its end, optionally returning its last history."""
    workflow_id = f"rerun-coordinator-{uuid.uuid4()}"
    acts = FakeActivities()
    async with await WorkflowEnvironment.start_time_skipping(**options) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_L,
            workflows=[rcw.RerunCoordinatorWorkflow, FakeCallExecutionWorkflow],
            activities=acts.queue_l(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                rcw.RerunCoordinatorWorkflow.run,
                workflow_input,
                id=workflow_id,
                task_queue=QUEUE_L,
                start_signal=start_signal,
                start_signal_args=list(start_signal_args),
            )
            for name, arg in later_signals:
                await handle.signal(name, arg)
            result = await asyncio.wait_for(handle.result(), timeout=120)
        if not fetch_history:
            return result
        return result, await handle.fetch_history()


@pytest.mark.parametrize(
    ("coordinator_eval_only", "merged_eval_only"), [(True, False), (False, True)]
)
@pytest.mark.asyncio
async def test_waiting_call_keeps_its_own_eval_only_across_restart(
    temporal_test_server_options,
    fake_call_workflow,
    monkeypatch,
    coordinator_eval_only,
    merged_eval_only,
):
    # The first batch of 5 reaches the threshold, so the merged call (last in
    # the pending list) is still waiting when the coordinator restarts.
    monkeypatch.setattr(rcw, "CONTINUE_AS_NEW_THRESHOLD", 6)
    monkeypatch.setattr(rcw, "LAUNCH_BATCH_SIZE", 5)
    call_ids = [str(uuid.uuid4()) for _ in range(10)]
    merged = str(uuid.uuid4())

    result = await _run(
        temporal_test_server_options,
        _input(call_ids, eval_only=coordinator_eval_only),
        start_signal="merge_calls",
        start_signal_args=[
            MergeCallsSignal(call_execution_ids=[merged], eval_only=merged_eval_only)
        ],
    )

    assert result.total_calls == 11
    assert result.completed_calls == 11
    assert _child_inputs[merged] == [merged_eval_only]
    for call_id in call_ids:
        assert _child_inputs[call_id] == [coordinator_eval_only]


@pytest.mark.asyncio
async def test_continued_input_per_call_flags_reach_the_children(
    temporal_test_server_options, fake_call_workflow
):
    """Flags carried in a continued run's input win over the input flag."""
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    state = RerunCoordinatorState(
        total_calls=3,
        completed_calls=1,
        failed_calls=0,
        launched_calls=1,
        all_call_ids=["done", a, b],
    )

    result = await _run(
        temporal_test_server_options,
        _input(
            [a, b],
            eval_only=True,
            state=state,
            all_call_ids=["done", a, b],
            call_eval_only=[False, True],
        ),
    )

    assert result.completed_calls == 3
    assert _child_inputs == {a: [False], b: [True]}


@pytest.mark.asyncio
async def test_input_without_per_call_flags_uses_the_input_flag(
    temporal_test_server_options, fake_call_workflow
):
    """A checkpoint written before per-call flags existed has no list."""
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    state = RerunCoordinatorState(
        total_calls=3,
        completed_calls=1,
        failed_calls=0,
        launched_calls=1,
        all_call_ids=[a, b, "done"],
    )
    workflow_input = _input([a, b], eval_only=True, state=state)
    assert workflow_input.call_eval_only is None

    result = await _run(temporal_test_server_options, workflow_input)

    assert result.completed_calls == 3
    assert _child_inputs == {a: [True], b: [True]}


@pytest.mark.asyncio
async def test_call_merged_in_first_task_of_a_continued_run_is_kept(
    temporal_test_server_options, fake_call_workflow
):
    pending, merged = str(uuid.uuid4()), str(uuid.uuid4())
    state = RerunCoordinatorState(
        total_calls=2,
        completed_calls=1,
        failed_calls=0,
        launched_calls=1,
        all_call_ids=["done", pending],
    )

    result = await _run(
        temporal_test_server_options,
        _input(
            [pending],
            eval_only=True,
            state=state,
            all_call_ids=["done", pending],
        ),
        start_signal="merge_calls",
        start_signal_args=[
            MergeCallsSignal(call_execution_ids=[merged], eval_only=False)
        ],
    )

    assert result.total_calls == 3
    assert result.completed_calls == 3
    assert _child_inputs == {pending: [True], merged: [False]}


@pytest.mark.asyncio
async def test_completion_in_first_task_of_a_continued_run_is_counted(
    temporal_test_server_options, fake_call_workflow
):
    first, second = str(uuid.uuid4()), str(uuid.uuid4())
    state = RerunCoordinatorState(
        total_calls=2,
        completed_calls=0,
        failed_calls=0,
        launched_calls=2,
        all_call_ids=[first, second],
    )

    result = await _run(
        temporal_test_server_options,
        _input([], state=state, all_call_ids=[first, second]),
        start_signal=SIGNAL_CALL_COMPLETED,
        start_signal_args=[
            CallCompletedSignal(call_id=first, status="COMPLETED", failed=False)
        ],
        later_signals=[
            (
                SIGNAL_CALL_COMPLETED,
                CallCompletedSignal(call_id=second, status="COMPLETED", failed=False),
            )
        ],
    )

    assert result.total_calls == 2
    assert result.completed_calls == 2


@pytest.mark.asyncio
async def test_runs_recorded_before_the_change_replay_unchanged(
    temporal_test_server_options, fake_call_workflow, monkeypatch
):
    """A history recorded without the patch markers replays on the new code."""
    with monkeypatch.context() as m:
        m.setattr(rcw.workflow, "patched", lambda _patch_id: False)
        result, history = await _run(
            temporal_test_server_options,
            _input([str(uuid.uuid4()), str(uuid.uuid4())]),
            fetch_history=True,
        )
    assert result.completed_calls == 2

    def replay():
        return Replayer(
            workflows=[rcw.RerunCoordinatorWorkflow],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ).replay_workflow(history, raise_on_replay_failure=False)

    assert (await replay()).replay_failure is None
