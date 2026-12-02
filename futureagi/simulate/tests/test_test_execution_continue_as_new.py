"""
TestExecutionWorkflow resume after continue-as-new (TH-11767).

A started call-exec child stays PENDING in the DB until it gets a slot, so a
resume that asks the DB which calls are unlaunched starts running children a
second time; Temporal rejects that and the whole run ended FAILED. Setup is
also skipped on resume, so children started after the restart lost the
workspace id.

These tests run the real workflow on a time-skipping server with fake
activities and a fake CallExecutionWorkflow that sleeps, then signals the
parent like the real one does.
"""

import asyncio
import sys
import types
import uuid
from collections import Counter
from datetime import timedelta

import pytest
from temporalio import activity, workflow
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from simulate.temporal.constants import (
    CALL_EXECUTION_WORKFLOW_ID_PREFIX,
    QUEUE_L,
    QUEUE_S,
)
from simulate.temporal.signals import SIGNAL_CALL_ANALYZING, SIGNAL_CALL_COMPLETED
from simulate.temporal.types import test_execution as te_types
from simulate.temporal.types.activities import (
    CreateCallRecordsInput,
    CreateCallRecordsOutput,
    FinalizeInput,
    GetUnlaunchedCallsInput,
    GetUnlaunchedCallsOutput,
    ReportErrorInput,
    SetupTestInput,
    SetupTestOutput,
)
from simulate.temporal.types.call_execution import CallExecutionInput
from simulate.temporal.workflows import test_execution_workflow as tew

CALL_WORKFLOW_MODULE = "ee.voice.temporal.workflows.call_execution_workflow"
WORKSPACE_ID = "workspace-w"

# Children signal the parent after this long. With a threshold of 50 the parent
# continues-as-new at t~0 (launch) and t~400 (ticks), then at t~900. 455 s
# keeps the signal burst well away from any continue-as-new.
CHILD_SLEEP = timedelta(seconds=455)

# (call_id, child run_id, workspace_id, parent run_id). Keyed by run id, so a
# replay cannot add a second entry, but a second start of the same call can.
_child_starts: set[tuple[str, str, str, str | None]] = set()


@workflow.defn(name="CallExecutionWorkflow")
class FakeCallExecutionWorkflow:
    @workflow.run
    async def run(self, input: CallExecutionInput) -> None:
        info = workflow.info()
        _child_starts.add(
            (
                input.call_id,
                info.run_id,
                input.workspace_id,
                info.parent.run_id if info.parent else None,
            )
        )
        # Still running (PENDING in the DB) while the parent restarts.
        await workflow.sleep(CHILD_SLEEP)
        parent = workflow.get_external_workflow_handle(input.test_workflow_id)
        await parent.signal(
            SIGNAL_CALL_ANALYZING, te_types.CallAnalyzingSignal(call_id=input.call_id)
        )
        await parent.signal(
            SIGNAL_CALL_COMPLETED,
            te_types.CallCompletedSignal(
                call_id=input.call_id, status="COMPLETED", failed=False
            ),
        )


class FakeActivities:
    def __init__(self, call_ids: list[str]):
        self.call_ids = call_ids
        self.unlaunched_lookups = 0
        self.tick_run_ids: set[str] = set()
        self.finalized: list[FinalizeInput] = []

    @activity.defn(name="setup_test_execution")
    async def setup(self, _input: SetupTestInput) -> SetupTestOutput:
        return SetupTestOutput(success=True, workspace_id=WORKSPACE_ID)

    @activity.defn(name="create_call_execution_records")
    async def create(self, _input: CreateCallRecordsInput) -> CreateCallRecordsOutput:
        return CreateCallRecordsOutput(
            call_ids=list(self.call_ids), total_created=len(self.call_ids)
        )

    @activity.defn(name="get_unlaunched_call_ids")
    async def unlaunched(
        self, _input: GetUnlaunchedCallsInput
    ) -> GetUnlaunchedCallsOutput:
        # Like the real query: no fake child reaches ONGOING, so every call is
        # still PENDING, started or not.
        self.unlaunched_lookups += 1
        return GetUnlaunchedCallsOutput(call_ids=list(self.call_ids))

    @activity.defn(name="update_test_execution_counts")
    async def update_counts(
        self, _test_execution_id: str, _completed: int, _failed: int
    ) -> None:
        self.tick_run_ids.add(activity.info().workflow_run_id)

    @activity.defn(name="finalize_test_execution")
    async def finalize(self, input: FinalizeInput) -> None:
        self.finalized.append(input)

    @activity.defn(name="report_workflow_error")
    async def report_error(self, _input: ReportErrorInput) -> None:
        return None

    def queue_l(self):
        return [self.setup, self.create, self.unlaunched, self.finalize]

    def queue_s(self):
        return [self.update_counts, self.report_error]


@pytest.fixture
def fake_call_workflow(monkeypatch):
    """Stand in for the EE CallExecutionWorkflow (CI may run without EE)."""
    module = types.ModuleType(CALL_WORKFLOW_MODULE)
    module.CallExecutionWorkflow = FakeCallExecutionWorkflow
    monkeypatch.setitem(sys.modules, CALL_WORKFLOW_MODULE, module)
    _child_starts.clear()
    yield
    _child_starts.clear()


def _input(state: te_types.TestExecutionState | None = None):
    return te_types.TestExecutionInput(
        test_execution_id=str(uuid.uuid4()),
        run_test_id=str(uuid.uuid4()),
        org_id="org-1",
        state=state,
    )


async def _run(acts, options, workflow_input, *, prestart=None):
    workflow_id = f"test-execution-{uuid.uuid4()}"
    async with await WorkflowEnvironment.start_time_skipping(**options) as env:
        async with (
            Worker(
                env.client,
                task_queue=QUEUE_L,
                workflows=[tew.TestExecutionWorkflow, FakeCallExecutionWorkflow],
                activities=acts.queue_l(),
                workflow_runner=UnsandboxedWorkflowRunner(),
            ),
            Worker(env.client, task_queue=QUEUE_S, activities=acts.queue_s()),
        ):
            if prestart is not None:
                await prestart(env.client, workflow_id)
            handle = await env.client.start_workflow(
                tew.TestExecutionWorkflow.run,
                workflow_input,
                id=workflow_id,
                task_queue=QUEUE_L,
            )
            return await asyncio.wait_for(handle.result(), timeout=120)


@pytest.mark.asyncio
async def test_resume_starts_each_call_once_and_keeps_the_workspace(
    temporal_test_server_options, fake_call_workflow, monkeypatch
):
    # 60 calls: the first 50 start, then the run continues-as-new with 10 left.
    monkeypatch.setattr(tew, "CONTINUE_AS_NEW_THRESHOLD", 50)
    # No stagger timers between launches.
    monkeypatch.setattr(tew, "LAUNCH_SUB_BATCH_SIZE", 1000)
    call_ids = [str(uuid.uuid4()) for _ in range(60)]
    acts = FakeActivities(call_ids)

    result = await _run(acts, temporal_test_server_options, _input())

    assert result.status == tew.TestExecutionModel.ExecutionStatus.COMPLETED
    assert result.error is None
    assert result.completed_calls == 60
    assert result.failed_calls == 0
    assert [f.status for f in acts.finalized] == [
        tew.TestExecutionModel.ExecutionStatus.COMPLETED
    ]

    # Each call-exec child started exactly once.
    starts = Counter(call_id for call_id, *_ in _child_starts)
    assert set(starts) == set(call_ids)
    assert set(starts.values()) == {1}

    # 50 children from the first run, 10 after the restart, all in workspace W.
    by_parent_run = Counter(parent_run for *_, parent_run in _child_starts)
    assert sorted(by_parent_run.values()) == [10, 50]
    assert {workspace for _, _, workspace, _ in _child_starts} == {WORKSPACE_ID}

    # The run also restarted while waiting (empty pending list), and no resume
    # asked the DB, which reports started children as unlaunched.
    assert len(acts.tick_run_ids) >= 2
    assert acts.unlaunched_lookups == 0


@pytest.mark.asyncio
async def test_resume_from_old_checkpoint_skips_a_call_that_is_still_running(
    temporal_test_server_options, fake_call_workflow
):
    """A checkpoint written before pending_call_ids existed still uses the DB
    lookup; a call whose child is still running must not fail the run."""
    running, unstarted = str(uuid.uuid4()), str(uuid.uuid4())
    acts = FakeActivities([running, unstarted])

    async def start_running_child(client, parent_workflow_id):
        await client.start_workflow(
            FakeCallExecutionWorkflow.run,
            CallExecutionInput(
                call_id=running,
                org_id="org-1",
                workspace_id=WORKSPACE_ID,
                test_workflow_id=parent_workflow_id,
                test_execution_id="te-1",
            ),
            id=f"{CALL_EXECUTION_WORKFLOW_ID_PREFIX}-{running}",
            task_queue=QUEUE_L,
        )

    legacy_state = te_types.TestExecutionState(
        status="LAUNCHING",
        total_calls=2,
        completed_calls=0,
        failed_calls=0,
        launched_calls=1,
    )

    result = await _run(
        acts,
        temporal_test_server_options,
        _input(legacy_state),
        prestart=start_running_child,
    )

    assert result.status == tew.TestExecutionModel.ExecutionStatus.COMPLETED
    assert result.completed_calls == 2
    assert acts.unlaunched_lookups == 1
    starts = Counter(call_id for call_id, *_ in _child_starts)
    assert starts == Counter({running: 1, unstarted: 1})
