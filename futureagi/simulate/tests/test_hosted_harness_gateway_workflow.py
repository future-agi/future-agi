import asyncio
import uuid

import pytest
from temporalio import activity, workflow
from temporalio.api.enums.v1 import EventType
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from simulate.temporal.constants import QUEUE_RUNNER
from simulate.temporal.types.hosted_harness_gateway import (
    HostedHarnessAttemptInput,
    HostedHarnessGatewayInput,
    HostedHarnessGatewayOutput,
    HostedHarnessLaunchFailureInput,
    HostedHarnessLaunchOutput,
    HostedHarnessLaunchRecoveryOutput,
    HostedHarnessPollOutput,
)
from simulate.temporal.workflows import hosted_harness_gateway_workflow as gateway
from simulate.temporal.workflows.hosted_harness_gateway_workflow import (
    HostedHarnessGatewayWorkflow,
)


class TransientPollActivities:
    def __init__(self) -> None:
        self.poll_calls = 0

    @activity.defn(name="launch_hosted_harness_job")
    async def launch(
        self, _input: HostedHarnessGatewayInput
    ) -> HostedHarnessLaunchOutput:
        return HostedHarnessLaunchOutput(attempt_id="attempt-1")

    @activity.defn(name="poll_hosted_harness_attempt")
    async def poll(self, _input: HostedHarnessAttemptInput) -> HostedHarnessPollOutput:
        self.poll_calls += 1
        if self.poll_calls <= 3:
            raise ApplicationError("temporary Daytona timeout")
        return HostedHarnessPollOutput(done=True, state="completed")

    @activity.defn(name="cancel_hosted_harness_attempt")
    async def cancel(
        self, _input: HostedHarnessAttemptInput
    ) -> HostedHarnessPollOutput:
        return HostedHarnessPollOutput(done=True, state="canceled")


@pytest.mark.asyncio
async def test_poll_retry_exhaustion_does_not_kill_running_guest(
    temporal_test_server_options,
):
    activities = TransientPollActivities()
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[HostedHarnessGatewayWorkflow],
            activities=[activities.launch, activities.poll, activities.cancel],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            result = await env.client.execute_workflow(
                HostedHarnessGatewayWorkflow.run,
                HostedHarnessGatewayInput(
                    job_id="job-1",
                    endpoint_base_url="https://example.test",
                    max_infrastructure_attempts=2,
                    initial_backoff_seconds=1,
                    max_backoff_seconds=2,
                ),
                id=f"hosted-poll-recovery-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )

    assert result.state == "completed"
    # The first activity invocation exhausts its three configured retries.
    # The workflow then starts a fresh observation instead of failing.
    assert activities.poll_calls == 4


class FailedLaunchActivities:
    def __init__(self) -> None:
        self.launch_calls = 0
        self.recorded_job_id = None

    @activity.defn(name="launch_hosted_harness_job")
    async def launch(
        self, _input: HostedHarnessGatewayInput
    ) -> HostedHarnessLaunchOutput:
        self.launch_calls += 1
        raise ApplicationError("platform simulator credential unavailable")

    @activity.defn(name="record_hosted_harness_launch_failure")
    async def record(
        self, input: HostedHarnessLaunchFailureInput
    ) -> HostedHarnessLaunchRecoveryOutput:
        self.recorded_job_id = input.job_id
        return HostedHarnessLaunchRecoveryOutput(state="failed")


@pytest.mark.asyncio
async def test_exhausted_launch_marks_job_failed_instead_of_leaving_it_queued(
    temporal_test_server_options,
):
    activities = FailedLaunchActivities()
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[HostedHarnessGatewayWorkflow],
            activities=[activities.launch, activities.record],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            result = await env.client.execute_workflow(
                HostedHarnessGatewayWorkflow.run,
                HostedHarnessGatewayInput(
                    job_id="job-prelaunch-failure",
                    endpoint_base_url="https://example.test",
                    max_infrastructure_attempts=2,
                    initial_backoff_seconds=1,
                    max_backoff_seconds=2,
                ),
                id=f"hosted-launch-failure-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )

    assert result.state == "failed"
    assert activities.launch_calls == 2
    assert activities.recorded_job_id == "job-prelaunch-failure"


class LostLaunchResponseActivities(FailedLaunchActivities):
    @activity.defn(name="record_hosted_harness_launch_failure")
    async def record(
        self, input: HostedHarnessLaunchFailureInput
    ) -> HostedHarnessLaunchRecoveryOutput:
        self.recorded_job_id = input.job_id
        return HostedHarnessLaunchRecoveryOutput(
            state="running", attempt_id="existing-attempt"
        )

    @activity.defn(name="poll_hosted_harness_attempt")
    async def poll(self, input: HostedHarnessAttemptInput) -> HostedHarnessPollOutput:
        assert input.attempt_id == "existing-attempt"
        return HostedHarnessPollOutput(done=True, state="completed")


@pytest.mark.asyncio
async def test_lost_launch_response_resumes_existing_attempt_instead_of_abandoning_it(
    temporal_test_server_options,
):
    activities = LostLaunchResponseActivities()
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[HostedHarnessGatewayWorkflow],
            activities=[activities.launch, activities.record, activities.poll],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            result = await env.client.execute_workflow(
                HostedHarnessGatewayWorkflow.run,
                HostedHarnessGatewayInput(
                    job_id="job-lost-launch-response",
                    endpoint_base_url="https://example.test",
                    max_infrastructure_attempts=2,
                    initial_backoff_seconds=1,
                    max_backoff_seconds=2,
                ),
                id=f"hosted-lost-launch-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )

    assert result.state == "completed"
    assert activities.launch_calls == 2
    assert activities.recorded_job_id == "job-lost-launch-response"


class LongRunningActivities:
    def __init__(self, *, settle_on=9, retry_on=(), after_turn=None):
        self.settle_on = settle_on
        self.retry_on = retry_on
        self.after_turn = after_turn
        self.launches = 0
        self.turns: list[tuple[str, str, str]] = []

    @activity.defn(name="launch_hosted_harness_job")
    async def launch(self, _: HostedHarnessGatewayInput) -> HostedHarnessLaunchOutput:
        self.launches += 1
        return HostedHarnessLaunchOutput(attempt_id=f"attempt-{self.launches}")

    @activity.defn(name="poll_hosted_harness_attempt")
    async def poll(self, input: HostedHarnessAttemptInput) -> HostedHarnessPollOutput:
        return self._observe("poll", input.attempt_id, "completed")

    @activity.defn(name="cancel_hosted_harness_attempt")
    async def cancel(self, input: HostedHarnessAttemptInput) -> HostedHarnessPollOutput:
        return self._observe("cancel", input.attempt_id, "canceled")

    def _observe(self, action, attempt_id, terminal_state):
        self.turns.append((action, attempt_id, activity.info().workflow_run_id))
        turn = len(self.turns)
        if self.after_turn is not None:
            self.after_turn(turn)
        if turn in self.retry_on:
            return HostedHarnessPollOutput(
                done=False, state="retry_wait", retryable=True
            )
        done = turn >= self.settle_on
        return HostedHarnessPollOutput(
            done=done, state=terminal_state if done else "pending"
        )


async def _run_long_job(options, acts, *, cancel=False):
    async with await WorkflowEnvironment.start_time_skipping(**options) as env:
        # The start payload predates checkpointing (no checkpoint key at all).
        handle = await env.client.start_workflow(
            "HostedHarnessGatewayWorkflow",
            {
                "job_id": "job-long",
                "endpoint_base_url": "https://example.test",
                "max_infrastructure_attempts": 3,
                "initial_backoff_seconds": 1,
                "max_backoff_seconds": 4,
            },
            result_type=HostedHarnessGatewayOutput,
            id=f"hosted-long-{uuid.uuid4()}",
            task_queue=QUEUE_RUNNER,
        )
        if cancel:
            await handle.signal(HostedHarnessGatewayWorkflow.cancel)
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[HostedHarnessGatewayWorkflow],
            activities=[acts.launch, acts.poll, acts.cancel],
            workflow_runner=UnsandboxedWorkflowRunner(),
            max_cached_workflows=0,  # Replay the recorded prefix on each task.
        ):
            result = await asyncio.wait_for(handle.result(), timeout=60)
        return result, await handle.fetch_history()


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["threshold", "server", "cancel"])
async def test_rollover_resumes_the_same_attempt(
    temporal_test_server_options, monkeypatch, trigger
):
    if trigger == "server":
        # The production turn threshold is well above the nine turns in this run.
        monkeypatch.setattr(
            workflow.Info, "is_continue_as_new_suggested", lambda _: True
        )
    else:
        monkeypatch.setattr(gateway, "_MAX_POLL_TURNS", 3, raising=False)

    acts = LongRunningActivities()
    cancel = trigger == "cancel"
    result, _ = await _run_long_job(temporal_test_server_options, acts, cancel=cancel)

    assert result == HostedHarnessGatewayOutput(
        "job-long", "canceled" if cancel else "completed"
    )
    assert acts.launches == 1
    assert [(action, attempt) for action, attempt, _ in acts.turns] == [
        ("cancel" if cancel else "poll", "attempt-1")
    ] * 9
    assert len({run_id for _, _, run_id in acts.turns}) > 1


@pytest.mark.asyncio
async def test_worker_upgrade_rotates_a_legacy_run_already_past_the_limit(
    temporal_test_server_options, monkeypatch
):
    # Record five polls with the old command sequence (no rollover marker).
    # The next workflow task must replay them, not replace the fourth poll with
    # a continuation or stay on the legacy path for the rest of the run.
    monkeypatch.setattr(gateway, "_MAX_POLL_TURNS", 100, raising=False)

    def upgrade(turn):
        if turn == 5:
            monkeypatch.setattr(gateway, "_MAX_POLL_TURNS", 3)

    acts = LongRunningActivities(after_turn=upgrade)
    result, _ = await _run_long_job(temporal_test_server_options, acts)

    assert result.state == "completed"
    assert acts.launches == 1
    run_ids = [run_id for _, _, run_id in acts.turns]
    assert len(set(run_ids[:5])) == 1
    assert run_ids[5] != run_ids[4]


@pytest.mark.asyncio
async def test_retry_after_rollover_uses_the_next_backoff(
    temporal_test_server_options, monkeypatch
):
    monkeypatch.setattr(gateway, "_MAX_POLL_TURNS", 2, raising=False)
    acts = LongRunningActivities(settle_on=4, retry_on=(1, 3))
    result, last_run = await _run_long_job(temporal_test_server_options, acts)

    assert result.state == "completed"
    assert acts.launches == 3
    assert [attempt for _, attempt, _ in acts.turns] == [
        "attempt-1",
        "attempt-2",
        "attempt-2",
        "attempt-3",
    ]
    assert acts.turns[1][2] != acts.turns[2][2]
    # The first run already slept for 1s on its retry. The resumed attempt's
    # retry waits 2s, not another 1s or a second 15s poll interval.
    assert [
        event.timer_started_event_attributes.start_to_fire_timeout.seconds
        for event in last_run.events
        if event.event_type == EventType.EVENT_TYPE_TIMER_STARTED
    ] == [2]


class CertifyWaitActivities:
    def __init__(self, *, wait_turns: int = 3, wait_seconds: float = 5.0) -> None:
        self.wait_turns = wait_turns
        self.wait_seconds = wait_seconds
        self.launch_calls = 0
        self.poll_calls = 0
        self.failure_records: list[HostedHarnessLaunchFailureInput] = []

    @activity.defn(name="launch_hosted_harness_job")
    async def launch(
        self, _input: HostedHarnessGatewayInput
    ) -> HostedHarnessLaunchOutput:
        self.launch_calls += 1
        if self.launch_calls <= self.wait_turns:
            return HostedHarnessLaunchOutput(wait_seconds=self.wait_seconds)
        return HostedHarnessLaunchOutput(attempt_id="attempt-after-cert")

    @activity.defn(name="poll_hosted_harness_attempt")
    async def poll(self, input: HostedHarnessAttemptInput) -> HostedHarnessPollOutput:
        assert input.attempt_id == "attempt-after-cert"
        self.poll_calls += 1
        return HostedHarnessPollOutput(done=True, state="completed")

    @activity.defn(name="record_hosted_harness_launch_failure")
    async def record(
        self, input: HostedHarnessLaunchFailureInput
    ) -> HostedHarnessLaunchRecoveryOutput:
        self.failure_records.append(input)
        return HostedHarnessLaunchRecoveryOutput(state="canceled")


@pytest.mark.asyncio
async def test_workflow_waits_for_sibling_cert_without_burning_retries(
    temporal_test_server_options,
):
    acts = CertifyWaitActivities(wait_turns=3, wait_seconds=5.0)
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[HostedHarnessGatewayWorkflow],
            activities=[acts.launch, acts.poll, acts.record],
            workflow_runner=UnsandboxedWorkflowRunner(),
            max_cached_workflows=0,
        ):
            handle = await env.client.start_workflow(
                HostedHarnessGatewayWorkflow.run,
                HostedHarnessGatewayInput(
                    job_id="job-cert-wait",
                    endpoint_base_url="https://example.test",
                    # Fewer infra retries than wait turns: waiting must not burn retries.
                    max_infrastructure_attempts=2,
                    initial_backoff_seconds=1,
                    max_backoff_seconds=2,
                ),
                id=f"hosted-cert-wait-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            result = await asyncio.wait_for(handle.result(), timeout=60)
            history = await handle.fetch_history()

    assert result == HostedHarnessGatewayOutput("job-cert-wait", "completed")
    assert acts.launch_calls == 4
    assert acts.poll_calls == 1
    assert acts.failure_records == []
    wait_timers = [
        event.timer_started_event_attributes.start_to_fire_timeout.seconds
        for event in history.events
        if event.event_type == EventType.EVENT_TYPE_TIMER_STARTED
    ]
    assert wait_timers == [5, 5, 5]


@pytest.mark.asyncio
async def test_workflow_cancel_signal_wakes_sibling_cert_wait_immediately(
    temporal_test_server_options,
):
    first_wait_entered = asyncio.Event()

    class CancelDuringWaitActivities(CertifyWaitActivities):
        @activity.defn(name="launch_hosted_harness_job")
        async def launch(
            self, _input: HostedHarnessGatewayInput
        ) -> HostedHarnessLaunchOutput:
            self.launch_calls += 1
            first_wait_entered.set()
            return HostedHarnessLaunchOutput(wait_seconds=60.0)

    acts = CancelDuringWaitActivities()
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[HostedHarnessGatewayWorkflow],
            activities=[acts.launch, acts.poll, acts.record],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                HostedHarnessGatewayWorkflow.run,
                HostedHarnessGatewayInput(
                    job_id="job-cert-wait-cancel",
                    endpoint_base_url="https://example.test",
                    max_infrastructure_attempts=2,
                    initial_backoff_seconds=1,
                    max_backoff_seconds=2,
                ),
                id=f"hosted-cert-wait-cancel-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            await asyncio.wait_for(first_wait_entered.wait(), timeout=15)
            await handle.signal(HostedHarnessGatewayWorkflow.cancel)
            result = await asyncio.wait_for(handle.result(), timeout=30)

    assert result == HostedHarnessGatewayOutput("job-cert-wait-cancel", "canceled")
    assert acts.launch_calls == 1
    assert len(acts.failure_records) == 1
    assert acts.failure_records[0].code == "launch_stopped"
    assert acts.failure_records[0].retryable is False


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["threshold", "server"])
async def test_workflow_cert_wait_rolls_over_via_continue_as_new(
    temporal_test_server_options, monkeypatch, trigger
):
    run_ids: list[str] = []

    class RolloverCertWaitActivities(CertifyWaitActivities):
        @activity.defn(name="launch_hosted_harness_job")
        async def launch(
            self, input: HostedHarnessGatewayInput
        ) -> HostedHarnessLaunchOutput:
            run_ids.append(activity.info().workflow_run_id)
            return await super().launch(input)

    if trigger == "server":
        monkeypatch.setattr(
            workflow.Info, "is_continue_as_new_suggested", lambda _: True
        )
    else:
        monkeypatch.setattr(gateway, "_MAX_POLL_TURNS", 2, raising=False)

    acts = RolloverCertWaitActivities(wait_turns=5, wait_seconds=5.0)
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[HostedHarnessGatewayWorkflow],
            activities=[acts.launch, acts.poll, acts.record],
            workflow_runner=UnsandboxedWorkflowRunner(),
            max_cached_workflows=0,
        ):
            result = await env.client.execute_workflow(
                HostedHarnessGatewayWorkflow.run,
                HostedHarnessGatewayInput(
                    job_id="job-cert-wait-rollover",
                    endpoint_base_url="https://example.test",
                    max_infrastructure_attempts=2,
                    initial_backoff_seconds=1,
                    max_backoff_seconds=2,
                ),
                id=f"hosted-cert-wait-rollover-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )

    assert result == HostedHarnessGatewayOutput("job-cert-wait-rollover", "completed")
    assert acts.launch_calls == 6
    assert acts.poll_calls == 1
    assert len(set(run_ids)) > 1
