from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from temporalio import activity
from temporalio.api.enums.v1 import EventType
from temporalio.client import WorkflowHandle
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from simulate.services import hosted_runner_slots as slots
from simulate.temporal.activities import hosted_runner as hr
from simulate.temporal.constants import QUEUE_RUNNER
from simulate.temporal.types.hosted_runner import (
    AcquireRunnerSlotInput,
    AcquireRunnerSlotOutput,
    BuildRunnerJobInput,
    BuildRunnerJobOutput,
    FinalizeRunnerInput,
    ReleaseRunnerSlotInput,
    RunHostedJobInput,
    RunHostedJobOutput,
    SimulationRunnerInput,
)
from simulate.temporal.workflows.simulation_runner_workflow import (
    SimulationRunnerWorkflow,
)


def test_slot_ledger_enforces_per_org_fairness_and_global_capacity_with_ttl(
    monkeypatch,
):
    monkeypatch.setattr(slots, "_get_redis_client", lambda: None)
    slots.clear_local_runner_slots()
    try:
        # Global cap=4, per-org cap=2: org-a cannot hold all 4 slots and starve org-b.
        assert slots.try_acquire_runner_slot(
            "job-a1",
            "org-a",
            global_limit=4,
            per_org_limit=2,
            ttl_seconds=60,
            now=100.0,
        ) == (True, "acquired")
        assert slots.try_acquire_runner_slot(
            "job-a2",
            "org-a",
            global_limit=4,
            per_org_limit=2,
            ttl_seconds=60,
            now=100.0,
        ) == (True, "acquired")
        assert slots.try_acquire_runner_slot(
            "job-a3",
            "org-a",
            global_limit=4,
            per_org_limit=2,
            ttl_seconds=60,
            now=100.0,
        ) == (False, "org_capacity")

        # Idempotent retry for an already-held job succeeds and renews.
        assert slots.try_acquire_runner_slot(
            "job-a1",
            "org-a",
            global_limit=4,
            per_org_limit=2,
            ttl_seconds=60,
            now=120.0,
        ) == (True, "already_held")

        # org-b immediately takes the remaining global slots.
        assert slots.try_acquire_runner_slot(
            "job-b1",
            "org-b",
            global_limit=4,
            per_org_limit=2,
            ttl_seconds=60,
            now=120.0,
        ) == (True, "acquired")
        assert slots.try_acquire_runner_slot(
            "job-b2",
            "org-b",
            global_limit=4,
            per_org_limit=2,
            ttl_seconds=60,
            now=120.0,
        ) == (True, "acquired")

        # Global cap is now full for org-c.
        assert slots.try_acquire_runner_slot(
            "job-c1",
            "org-c",
            global_limit=4,
            per_org_limit=2,
            ttl_seconds=60,
            now=120.0,
        ) == (False, "global_capacity")

        # Releasing job-a2 immediately admits org-c.
        slots.release_runner_slot("job-a2", "org-a")
        assert slots.try_acquire_runner_slot(
            "job-c1",
            "org-c",
            global_limit=4,
            per_org_limit=2,
            ttl_seconds=60,
            now=120.0,
        ) == (True, "acquired")

        # Renewing job-a1 keeps it alive past t=180 while unrenewed leases expire.
        assert slots.renew_runner_slot("job-a1", "org-a", ttl_seconds=60, now=170.0)
        assert slots.try_acquire_runner_slot(
            "job-c2",
            "org-c",
            global_limit=4,
            per_org_limit=2,
            ttl_seconds=60,
            now=190.0,
        ) == (True, "acquired")
    finally:
        slots.clear_local_runner_slots()


def test_run_hosted_sdk_job_returns_worker_busy_immediately_when_requeue_enabled(
    monkeypatch,
):
    sem = asyncio.Semaphore(0)
    monkeypatch.setattr(hr, "_child_semaphore", sem)
    inp = RunHostedJobInput(
        job_id="job-busy-1",
        run_id="run-busy-1",
        mode="chat",
        job_json=json.dumps({"metadata": {}, "voice": {}}),
        run_seconds=300,
        org_id="org-1",
        requeue_on_busy=True,
    )
    out = asyncio.run(hr.run_hosted_sdk_job(inp))
    assert out.phase == "worker_busy"
    assert out.detail == "worker_at_child_capacity"


class _AdmissionAndRequeueActivities:
    def __init__(self, *, wait_polls: int = 2, busy_bounces: int = 2) -> None:
        self.wait_polls = wait_polls
        self.busy_bounces = busy_bounces
        self.acquire_calls = 0
        self.release_calls = 0
        self.run_calls: list[RunHostedJobInput] = []
        self.finalized: list[FinalizeRunnerInput] = []

    @activity.defn(name="build_runner_job")
    async def build(self, input: BuildRunnerJobInput) -> BuildRunnerJobOutput:
        return BuildRunnerJobOutput(
            job_id="job-admit-1",
            run_id=input.run_test_id,
            mode=input.mode,
            job_json=json.dumps({"metadata": {}}),
            run_seconds=600,
        )

    @activity.defn(name="acquire_hosted_runner_slot")
    async def acquire(self, input: AcquireRunnerSlotInput) -> AcquireRunnerSlotOutput:
        assert input.org_id == "org-fair"
        self.acquire_calls += 1
        admitted = self.acquire_calls > self.wait_polls
        return AcquireRunnerSlotOutput(
            admitted=admitted,
            reason="acquired" if admitted else "org_capacity",
        )

    @activity.defn(name="release_hosted_runner_slot")
    async def release(self, _input: ReleaseRunnerSlotInput) -> None:
        self.release_calls += 1

    @activity.defn(name="run_hosted_sdk_job")
    async def run(self, input: RunHostedJobInput) -> RunHostedJobOutput:
        self.run_calls.append(input)
        if len(self.run_calls) <= self.busy_bounces:
            return RunHostedJobOutput(
                phase="worker_busy",
                return_code=0,
                detail="worker_at_child_capacity",
            )
        return RunHostedJobOutput(
            phase="completed",
            return_code=0,
            submission_status="submitted",
            report_hash="sha256:abc",
        )

    @activity.defn(name="finalize_hosted_execution")
    async def finalize(self, input: FinalizeRunnerInput) -> str:
        self.finalized.append(input)
        return "ok"


@pytest.mark.asyncio
async def test_simulation_runner_workflow_waits_for_slot_and_requeues_from_busy_worker(
    temporal_test_server_options,
):
    acts = _AdmissionAndRequeueActivities(wait_polls=2, busy_bounces=2)
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[SimulationRunnerWorkflow],
            activities=[
                acts.build,
                acts.acquire,
                acts.release,
                acts.run,
                acts.finalize,
            ],
            workflow_runner=UnsandboxedWorkflowRunner(),
            max_cached_workflows=0,
        ):
            result = await env.client.execute_workflow(
                SimulationRunnerWorkflow.run,
                SimulationRunnerInput(
                    test_execution_id="exec-1",
                    run_test_id="rt-1",
                    org_id="org-fair",
                    mode="voice_sip",
                ),
                id=f"hosted-sdk-slot-admit-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )

    assert result.status == "COMPLETED"
    assert acts.acquire_calls == 3
    assert len(acts.run_calls) == 3
    assert all(
        call.requeue_on_busy is True and call.org_id == "org-fair"
        for call in acts.run_calls
    )
    assert len(acts.finalized) == 1
    assert acts.finalized[0].job_phase == "completed"


async def _wait_until_parked_in_busy_backoff(handle: WorkflowHandle) -> None:
    # The first timer is the busy-worker backoff (wait_polls=0 means the slot
    # is admitted without a wait timer), and it starts only after Temporal has
    # recorded the run_hosted_sdk_job completion.
    while True:
        async for event in handle.fetch_history_events():
            if event.event_type == EventType.EVENT_TYPE_TIMER_STARTED:
                return
        await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_simulation_runner_workflow_releases_slot_when_cancelled_while_waiting_on_busy_worker(
    temporal_test_server_options,
):
    acts = _AdmissionAndRequeueActivities(wait_polls=0, busy_bounces=100)
    first_busy = asyncio.Event()
    orig_run = acts.run

    @activity.defn(name="run_hosted_sdk_job")
    async def busy_run(input: RunHostedJobInput) -> RunHostedJobOutput:
        out = await orig_run(input)
        first_busy.set()
        return out

    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[SimulationRunnerWorkflow],
            activities=[
                acts.build,
                acts.acquire,
                acts.release,
                busy_run,
                acts.finalize,
            ],
            workflow_runner=UnsandboxedWorkflowRunner(),
            max_cached_workflows=0,
        ):
            handle = await env.client.start_workflow(
                SimulationRunnerWorkflow.run,
                SimulationRunnerInput(
                    test_execution_id="exec-cancel",
                    run_test_id="rt-cancel",
                    org_id="org-fair",
                    mode="chat",
                ),
                id=f"hosted-sdk-slot-cancel-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            await asyncio.wait_for(first_busy.wait(), timeout=10)
            # first_busy fires inside the activity, before the server records
            # its completion. Cancelling right then races that completion: the
            # time-skipping test server rejects a cancel of an activity it has
            # just closed (ACTIVITY_UNKNOWN) and the workflow stalls. Cancel
            # only once the workflow is parked in the busy backoff timer.
            await asyncio.wait_for(
                _wait_until_parked_in_busy_backoff(handle), timeout=10
            )
            await handle.cancel()
            result = await asyncio.wait_for(handle.result(), timeout=30)

    assert result.status == "CANCELLED"
    assert acts.release_calls == 1
    assert acts.finalized[-1].job_phase == "cancelled"
