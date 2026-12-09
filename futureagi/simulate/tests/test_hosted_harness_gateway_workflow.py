import asyncio
import uuid
from dataclasses import replace
from datetime import timedelta

import pytest
from temporalio import activity, workflow
from temporalio.api.enums.v1 import EventType
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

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


@pytest.mark.asyncio
async def test_launch_heartbeats_while_the_provider_call_is_blocked(monkeypatch):
    from simulate.temporal.activities import hosted_harness_gateway as activities

    env = ActivityEnvironment()
    env.info = replace(env.info, heartbeat_timeout=timedelta(milliseconds=120))
    pulses = []
    pulsed = asyncio.Event()

    def on_heartbeat(*details):
        pulses.append(details)
        if len(pulses) == 2:
            pulsed.set()

    async def blocked(_launch):
        await asyncio.wait_for(pulsed.wait(), timeout=3)
        return "claimed-attempt"

    env.on_heartbeat = on_heartbeat
    monkeypatch.setattr(activities, "_run_db", blocked)
    result = await env.run(
        activities.launch_hosted_harness_job,
        HostedHarnessGatewayInput("job", "https://example.test", 2, 1, 2),
    )
    assert result.attempt_id == "claimed-attempt"
    assert all(details == () for details in pulses)


class DeadLaunchWorker:
    @activity.defn(name="launch_hosted_harness_job")
    async def launch(
        self, _input: HostedHarnessGatewayInput
    ) -> HostedHarnessLaunchOutput:
        info = activity.info()
        self.timeout = info.heartbeat_timeout
        if info.attempt == 1:
            # No response or further heartbeat after dispatch, just as on worker death.
            activity.heartbeat()
            activity.raise_complete_async()
        self.attempt = info.attempt
        self.retry_delay = info.current_attempt_scheduled_time - info.scheduled_time
        return HostedHarnessLaunchOutput(attempt_id="claimed-attempt")

    @activity.defn(name="poll_hosted_harness_attempt")
    async def poll(self, input: HostedHarnessAttemptInput) -> HostedHarnessPollOutput:
        assert input.attempt_id == "claimed-attempt"
        return HostedHarnessPollOutput(done=True, state="completed")


@pytest.mark.asyncio
async def test_dead_launch_worker_retries_on_heartbeat(temporal_test_server_options):
    activities = DeadLaunchWorker()
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[HostedHarnessGatewayWorkflow],
            activities=[activities.launch, activities.poll],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            result = await env.client.execute_workflow(
                HostedHarnessGatewayWorkflow.run,
                HostedHarnessGatewayInput("job", "https://example.test", 2, 1, 2),
                id=f"dead-launch-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
                execution_timeout=timedelta(minutes=3),
            )
    assert result.state == "completed"
    assert activities.timeout == timedelta(seconds=30)
    assert activities.attempt == 2
    assert activities.retry_delay < timedelta(minutes=2)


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


class SupersededLaunchActivities:
    def __init__(self) -> None:
        self.recovered: list[str] = []

    @activity.defn(name="launch_hosted_harness_job")
    async def launch(
        self, _input: HostedHarnessGatewayInput
    ) -> HostedHarnessLaunchOutput:
        raise ApplicationError(
            "A newer run owns this launch",
            type="launch_cycle_superseded",
            non_retryable=True,
        )

    @activity.defn(name="record_hosted_harness_launch_failure")
    async def record(
        self, input: HostedHarnessLaunchFailureInput
    ) -> HostedHarnessLaunchRecoveryOutput:
        self.recovered.append(input.job_id)
        return HostedHarnessLaunchRecoveryOutput(state="superseded")


async def _run_superseded(env, job_id):
    handle = await env.client.start_workflow(
        HostedHarnessGatewayWorkflow.run,
        HostedHarnessGatewayInput(
            job_id=job_id,
            endpoint_base_url="https://example.test",
            max_infrastructure_attempts=2,
            initial_backoff_seconds=1,
            max_backoff_seconds=2,
            cycle_start=1,
        ),
        id=f"hosted-superseded-{uuid.uuid4()}",
        task_queue=QUEUE_RUNNER,
    )
    return await handle.result(), await handle.fetch_history()


@pytest.mark.asyncio
async def test_a_superseded_launch_recorded_before_the_return_replays_its_recovery(
    temporal_test_server_options, monkeypatch
):
    activities = SupersededLaunchActivities()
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
            # A worker from before the superseded return: the launch's superseded error
            # is followed by the recovery activity, and no marker is recorded.
            with monkeypatch.context() as old_worker:
                old_worker.setattr(gateway.workflow, "patched", lambda _patch_id: False)
                old, old_history = await _run_superseded(env, "job-old-history")
            new, new_history = await _run_superseded(env, "job-new-history")

    assert old.state == new.state == "superseded"
    # Only the old history ran the recovery; a new one returns without it.
    assert activities.recovered == ["job-old-history"]
    # The upgraded workflow replays both histories without a nondeterminism error.
    replayer = Replayer(
        workflows=[HostedHarnessGatewayWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
    )
    await replayer.replay_workflow(old_history)
    await replayer.replay_workflow(new_history)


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
