"""Concurrent hosted sandbox activities do not serialize on one thread and
cancel activity failures do not kill the gateway workflow."""

from __future__ import annotations

import asyncio
import threading
import uuid
from unittest.mock import patch

import pytest
from temporalio import activity
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from simulate.temporal.activities import evidence_reproduce, hosted_runner
from simulate.temporal.constants import QUEUE_RUNNER
from simulate.temporal.types.evidence_reproduce import EvidenceReproduceInput
from simulate.temporal.types.hosted_harness_gateway import (
    HostedHarnessAttemptInput,
    HostedHarnessCancelWaitingInput,
    HostedHarnessGatewayInput,
    HostedHarnessGatewayOutput,
    HostedHarnessLaunchOutput,
    HostedHarnessLaunchRecoveryInput,
    HostedHarnessLaunchRecoveryOutput,
    HostedHarnessPollOutput,
    HostedHarnessSlotAcquireInput,
    HostedHarnessSlotAcquireOutput,
)
from simulate.temporal.workflows.hosted_harness_gateway_workflow import (
    HostedHarnessGatewayWorkflow,
)


def test_hosted_runner_run_db_runs_concurrent_calls_on_separate_threads():
    started = threading.Barrier(2, timeout=2.0)

    def step() -> int:
        started.wait()
        return threading.get_ident()

    async def both() -> tuple[int, int]:
        return await asyncio.gather(
            hosted_runner._run_db(step), hosted_runner._run_db(step)
        )

    first, second = asyncio.run(both())
    assert first != second


def test_evidence_reproduce_runs_concurrently_with_hosted_runner_run_db(monkeypatch):
    from simulate.services import evidence_reproduce as service

    started = threading.Barrier(2, timeout=2.0)
    threads: list[int] = []

    def slow_runner_step() -> int:
        started.wait()
        return threading.get_ident()

    def reproduce_step(_import_id: str) -> bool:
        started.wait()
        threads.append(threading.get_ident())
        return True

    monkeypatch.setattr(service, "advance_reproduce", reproduce_step)

    async def both():
        return await asyncio.gather(
            hosted_runner._run_db(slow_runner_step),
            evidence_reproduce.advance_evidence_reproduce(
                EvidenceReproduceInput(evidence_import_id="imp-1")
            ),
        )

    runner_tid, look = asyncio.run(both())
    assert look.done is True
    assert len(threads) == 1
    assert runner_tid != threads[0]


def test_hosted_runner_run_db_recycles_connections_on_error():
    closed: list[int] = []

    def boom():
        raise RuntimeError("boom")

    with (
        patch.object(
            hosted_runner,
            "close_old_connections",
            side_effect=lambda: closed.append(threading.get_ident()),
        ),
        pytest.raises(RuntimeError, match="boom"),
    ):
        asyncio.run(hosted_runner._run_db(boom))

    # Called both before and in finally on the same worker thread.
    assert len(closed) == 2
    assert closed[0] == closed[1]


@pytest.mark.asyncio
async def test_gateway_workflow_retries_cancel_activity_after_activity_error(
    temporal_test_server_options,
):
    cancel_calls = 0
    poll_started = asyncio.Event()

    @activity.defn(name="acquire_hosted_harness_slot")
    async def fake_acquire(
        input: HostedHarnessSlotAcquireInput,
    ) -> HostedHarnessSlotAcquireOutput:
        return HostedHarnessSlotAcquireOutput(admitted=True, slot_id="slot-1")

    @activity.defn(name="recover_or_release_hosted_harness_launch")
    async def fake_recover(
        input: HostedHarnessLaunchRecoveryInput,
    ) -> HostedHarnessLaunchRecoveryOutput:
        return HostedHarnessLaunchRecoveryOutput(state="queued")

    @activity.defn(name="cancel_waiting_hosted_harness_job")
    async def fake_cancel_waiting(
        input: HostedHarnessCancelWaitingInput,
    ) -> HostedHarnessGatewayOutput:
        return HostedHarnessGatewayOutput(job_id=input.job_id, state="canceled")

    @activity.defn(name="launch_hosted_harness_job")
    async def fake_launch(
        input: HostedHarnessGatewayInput,
    ) -> HostedHarnessLaunchOutput:
        return HostedHarnessLaunchOutput(attempt_id="attempt-1")

    @activity.defn(name="poll_hosted_harness_attempt")
    async def fake_poll(
        input: HostedHarnessAttemptInput,
    ) -> HostedHarnessPollOutput:
        poll_started.set()
        return HostedHarnessPollOutput(done=False, state="running")

    @activity.defn(name="cancel_hosted_harness_attempt")
    async def fake_cancel(
        input: HostedHarnessAttemptInput,
    ) -> HostedHarnessPollOutput:
        nonlocal cancel_calls
        cancel_calls += 1
        if cancel_calls == 1:
            raise ApplicationError("cancel timed out", non_retryable=True)
        return HostedHarnessPollOutput(done=True, state="canceled")

    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[HostedHarnessGatewayWorkflow],
            activities=[
                fake_acquire,
                fake_recover,
                fake_cancel_waiting,
                fake_launch,
                fake_poll,
                fake_cancel,
            ],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                HostedHarnessGatewayWorkflow.run,
                HostedHarnessGatewayInput(
                    job_id="job-cancel-retry",
                    endpoint_base_url="http://localhost:8000",
                    max_infrastructure_attempts=2,
                    initial_backoff_seconds=1,
                    max_backoff_seconds=2,
                ),
                id=f"test-cancel-retry-{uuid.uuid4().hex}",
                task_queue=QUEUE_RUNNER,
            )
            await asyncio.wait_for(poll_started.wait(), timeout=10)
            await handle.signal(HostedHarnessGatewayWorkflow.cancel)
            result = await asyncio.wait_for(handle.result(), timeout=15)

    assert result.state == "canceled"
    assert cancel_calls == 2
