"""
TestExecutionWorkflow resume after continue-as-new.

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
import dataclasses
import json
import sys
import types
import uuid
from collections import Counter
from datetime import timedelta

import pytest
from temporalio import activity, workflow
from temporalio.api.enums.v1 import EventType
from temporalio.common import WorkflowIDReusePolicy
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker
from temporalio.workflow import ParentClosePolicy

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

    @activity.defn(name="create_call_execution_records_bounded")
    async def create_bounded(
        self, _input: CreateCallRecordsInput
    ) -> CreateCallRecordsOutput:
        return await self.create(_input)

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
        return [
            self.setup,
            self.create,
            self.create_bounded,
            self.unlaunched,
            self.finalize,
        ]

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


def _old_checkpoint(**fields) -> dict:
    """A checkpoint as the workflow wrote it before workspace_id and
    pending_call_ids existed: the payload has no such keys at all."""
    return {"analyzing_calls": 0, **fields}


def _input(state: te_types.TestExecutionState | dict | None = None):
    return te_types.TestExecutionInput(
        test_execution_id=str(uuid.uuid4()),
        run_test_id=str(uuid.uuid4()),
        org_id="org-1",
        state=state,
    )


async def _run(
    acts,
    options,
    workflow_input,
    *,
    prestart=None,
    workflow_class=tew.TestExecutionWorkflow,
    extra_workflows=(),
    fetch_histories=False,
):
    """Run the workflow to its end. With fetch_histories, also return the
    history of its first run and of its last run."""
    workflow_id = f"test-execution-{uuid.uuid4()}"
    async with await WorkflowEnvironment.start_time_skipping(**options) as env:
        async with (
            Worker(
                env.client,
                task_queue=QUEUE_L,
                workflows=[workflow_class, FakeCallExecutionWorkflow, *extra_workflows],
                activities=acts.queue_l(),
                workflow_runner=UnsandboxedWorkflowRunner(),
            ),
            Worker(env.client, task_queue=QUEUE_S, activities=acts.queue_s()),
        ):
            if prestart is not None:
                await prestart(env.client, workflow_id)
            handle = await env.client.start_workflow(
                workflow_class.run,
                workflow_input,
                id=workflow_id,
                task_queue=QUEUE_L,
            )
            first_run_id = handle.result_run_id
            result = await asyncio.wait_for(handle.result(), timeout=120)
        if not fetch_histories:
            return result
        first_run = await env.client.get_workflow_handle(
            workflow_id, run_id=first_run_id
        ).fetch_history()
        # A handle from start_workflow has no fixed run, so this is the last run.
        last_run = await handle.fetch_history()
        return result, first_run, last_run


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

    legacy_state = _old_checkpoint(
        status="LAUNCHING",
        total_calls=2,
        completed_calls=0,
        failed_calls=0,
        launched_calls=1,
    )

    result, _first_run, history = await _run(
        acts,
        temporal_test_server_options,
        _input(legacy_state),
        prestart=start_running_child,
        fetch_histories=True,
    )

    assert result.status == tew.TestExecutionModel.ExecutionStatus.COMPLETED
    assert result.completed_calls == 2
    assert acts.unlaunched_lookups == 1
    starts = Counter(call_id for call_id, *_ in _child_starts)
    assert starts == Counter({running: 1, unstarted: 1})

    # The new path (patch marker, then a start that finds the running child,
    # then a skip) replays too.
    kinds = {event.event_type for event in history.events}
    assert EventType.EVENT_TYPE_MARKER_RECORDED in kinds
    assert EventType.EVENT_TYPE_START_CHILD_WORKFLOW_EXECUTION_FAILED in kinds
    assert (await _replay(history)).replay_failure is None


@workflow.defn(name="TestExecutionWorkflow")
class _BeforeSkipGuard(tew.TestExecutionWorkflow):
    """The workflow as runs recorded before this change ran it: a start that
    finds the call's child already there fails the run, and the checkpoint
    carries neither the workspace nor the pending call ids."""

    @workflow.run
    async def run(
        self, input: te_types.TestExecutionInput
    ) -> te_types.TestExecutionOutput:
        return await super().run(input)

    async def _launch_batch(self, input, call_ids):
        from ee.voice.temporal.workflows.call_execution_workflow import (
            CallExecutionWorkflow,
        )

        for i, call_id in enumerate(call_ids):
            if i > 0 and i % tew.LAUNCH_SUB_BATCH_SIZE == 0:
                await workflow.sleep(tew.LAUNCH_SUB_BATCH_DELAY_SECONDS)
            await workflow.start_child_workflow(
                CallExecutionWorkflow.run,
                CallExecutionInput(
                    call_id=call_id,
                    org_id=input.org_id,
                    workspace_id=self._workspace_id or "",
                    test_workflow_id=workflow.info().workflow_id,
                    test_execution_id=input.test_execution_id,
                ),
                id=f"{CALL_EXECUTION_WORKFLOW_ID_PREFIX}-{call_id}",
                task_queue=QUEUE_L,
                id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
                parent_close_policy=ParentClosePolicy.ABANDON,
            )
        return len(call_ids)

    async def _checkpoint(self, input):
        state = {
            "status": self._status,
            "total_calls": self._total_calls,
            "completed_calls": self._completed_calls,
            "failed_calls": self._failed_calls,
            "launched_calls": self._launched_calls,
            "analyzing_calls": self._analyzing_calls,
        }
        workflow.continue_as_new({**dataclasses.asdict(input), "state": state})
        return te_types.TestExecutionOutput(status="CHECKPOINT")


def _replay(history):
    return Replayer(
        workflows=[tew.TestExecutionWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ).replay_workflow(history, raise_on_replay_failure=False)


@pytest.mark.asyncio
async def test_runs_recorded_before_the_change_replay_unchanged(
    temporal_test_server_options, fake_call_workflow, monkeypatch
):
    """A run recorded by the old workflow continues-as-new with a checkpoint
    that lacks the new keys, then its resume fails on a call that is still
    running. Both histories must replay on the new workflow."""
    monkeypatch.setattr(tew, "CONTINUE_AS_NEW_THRESHOLD", 50)
    monkeypatch.setattr(tew, "LAUNCH_SUB_BATCH_SIZE", 1000)
    acts = FakeActivities([str(uuid.uuid4()) for _ in range(60)])

    result, first_run, resumed_run = await _run(
        acts,
        temporal_test_server_options,
        _input(),
        workflow_class=_BeforeSkipGuard,
        fetch_histories=True,
    )

    # What the old workflow recorded: the first run continued-as-new, and the
    # resume asked the DB, hit a running child and failed the run.
    assert result.status == tew.TestExecutionModel.ExecutionStatus.FAILED
    assert acts.unlaunched_lookups == 1
    assert (
        first_run.events[-1].event_type
        == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_CONTINUED_AS_NEW
    )
    resumed_input = json.loads(
        resumed_run.events[0]
        .workflow_execution_started_event_attributes.input.payloads[0]
        .data
    )
    assert "pending_call_ids" not in resumed_input["state"]
    assert "workspace_id" not in resumed_input["state"]
    events = list(resumed_run.events)
    failed_at = next(
        i
        for i, event in enumerate(events)
        if event.event_type
        == EventType.EVENT_TYPE_START_CHILD_WORKFLOW_EXECUTION_FAILED
    )
    next_activity = next(
        event
        for event in events[failed_at:]
        if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
    )
    assert (
        next_activity.activity_task_scheduled_event_attributes.activity_type.name
        == "report_workflow_error"
    )

    assert (await _replay(first_run)).replay_failure is None
    assert (await _replay(resumed_run)).replay_failure is None
    # Without the patch guard, the resumed run would not replay.
    with monkeypatch.context() as m:
        m.setattr(tew.workflow, "patched", lambda _patch_id: True)
        assert (await _replay(resumed_run)).replay_failure is not None


@workflow.defn(name="FinishedCallStandIn")
class _FinishedCall:
    @workflow.run
    async def run(self) -> None:
        return None


@pytest.mark.asyncio
async def test_resume_from_old_checkpoint_does_not_start_a_finished_call_again(
    temporal_test_server_options, fake_call_workflow
):
    """After a checkpoint written before pending_call_ids existed, the DB can
    still report a call PENDING whose child already finished. The resume must
    not start that call again."""
    finished, unstarted = str(uuid.uuid4()), str(uuid.uuid4())
    acts = FakeActivities([finished, unstarted])

    async def finish_a_child(client, _parent_workflow_id):
        await client.execute_workflow(
            _FinishedCall.run,
            id=f"{CALL_EXECUTION_WORKFLOW_ID_PREFIX}-{finished}",
            task_queue=QUEUE_L,
        )

    legacy_state = _old_checkpoint(
        status="LAUNCHING",
        total_calls=2,
        completed_calls=1,
        failed_calls=0,
        launched_calls=1,
        analyzing_calls=1,
    )

    result = await _run(
        acts,
        temporal_test_server_options,
        _input(legacy_state),
        prestart=finish_a_child,
        extra_workflows=[_FinishedCall],
    )

    assert result.status == tew.TestExecutionModel.ExecutionStatus.COMPLETED
    assert result.completed_calls == 2
    assert acts.unlaunched_lookups == 1
    starts = Counter(call_id for call_id, *_ in _child_starts)
    assert starts == Counter({unstarted: 1})


@pytest.mark.asyncio
async def test_a_new_checkpoint_resumed_by_an_older_worker_replays_its_lookup(
    temporal_test_server_options, fake_call_workflow, monkeypatch
):
    """During a rollout an older worker can take a continued run's first task.
    It ignores the pending list in the checkpoint and asks the DB; the history
    it records must still replay once a newer worker picks the run up."""
    acts = FakeActivities([])  # the DB reports no unlaunched call
    new_checkpoint = te_types.TestExecutionState(
        status="RUNNING",
        total_calls=1,
        completed_calls=1,
        failed_calls=0,
        launched_calls=1,
        analyzing_calls=1,
        workspace_id=WORKSPACE_ID,
        pending_call_ids=[],
    )

    # Record as a worker that does not know the resume patch.
    with monkeypatch.context() as m:
        m.setattr(
            tew.workflow,
            "patched",
            lambda patch_id: patch_id != tew.RESUME_FROM_PENDING_LIST_PATCH,
        )
        result, _first_run, history = await _run(
            acts,
            temporal_test_server_options,
            _input(new_checkpoint),
            fetch_histories=True,
        )

    assert result.status == tew.TestExecutionModel.ExecutionStatus.COMPLETED
    assert acts.unlaunched_lookups == 1
    assert (await _replay(history)).replay_failure is None
    # Without the resume guard, the newer worker would skip the lookup.
    with monkeypatch.context() as m:
        m.setattr(tew.workflow, "patched", lambda _patch_id: True)
        assert (await _replay(history)).replay_failure is not None
