import asyncio
import uuid
from dataclasses import replace
from datetime import timedelta

import pytest
from temporalio import activity, workflow
from temporalio.api.enums.v1 import EventType
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

from simulate.temporal.constants import QUEUE_RUNNER
from simulate.temporal.types.hosted_harness_gateway import (
    HostedHarnessAttemptInput,
    HostedHarnessCancelWaitingInput,
    HostedHarnessGatewayInput,
    HostedHarnessGatewayOutput,
    HostedHarnessLaunchFailureInput,
    HostedHarnessLaunchOutput,
    HostedHarnessLaunchRecoveryInput,
    HostedHarnessLaunchRecoveryOutput,
    HostedHarnessPollOutput,
    HostedHarnessSlotAcquireInput,
    HostedHarnessSlotAcquireOutput,
)
from simulate.temporal.workflows import hosted_harness_gateway_workflow as gateway
from simulate.temporal.workflows.hosted_harness_gateway_workflow import (
    HostedHarnessGatewayWorkflow,
)


class TransientPollActivities:
    def __init__(self) -> None:
        self.poll_calls = 0

    @activity.defn(name="acquire_hosted_harness_slot")
    async def acquire(
        self, _input: HostedHarnessSlotAcquireInput
    ) -> HostedHarnessSlotAcquireOutput:
        return HostedHarnessSlotAcquireOutput(admitted=True, slot_id="slot-1")

    @activity.defn(name="recover_or_release_hosted_harness_launch")
    async def recover(
        self, _input: HostedHarnessLaunchRecoveryInput
    ) -> HostedHarnessLaunchRecoveryOutput:
        return HostedHarnessLaunchRecoveryOutput(state="queued")

    @activity.defn(name="cancel_waiting_hosted_harness_job")
    async def cancel_waiting(
        self, input: HostedHarnessCancelWaitingInput
    ) -> HostedHarnessGatewayOutput:
        return HostedHarnessGatewayOutput(job_id=input.job_id, state="canceled")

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
            activities=[
                activities.acquire,
                activities.recover,
                activities.cancel_waiting,
                activities.launch,
                activities.poll,
                activities.cancel,
            ],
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
        return HostedHarnessLaunchOutput(attempt_id="claimed-attempt")

    env.on_heartbeat = on_heartbeat
    monkeypatch.setattr(activities, "_run_db", blocked)
    result = await env.run(
        activities.launch_hosted_harness_job,
        HostedHarnessGatewayInput("job", "https://example.test", 2, 1, 2),
    )
    assert result.attempt_id == "claimed-attempt"
    assert all(details == () for details in pulses)


class DeadLaunchWorker:
    def __init__(self) -> None:
        self.calls = 0

    @activity.defn(name="acquire_hosted_harness_slot")
    async def acquire(
        self, _input: HostedHarnessSlotAcquireInput
    ) -> HostedHarnessSlotAcquireOutput:
        return HostedHarnessSlotAcquireOutput(admitted=True, slot_id="slot-dead")

    @activity.defn(name="recover_or_release_hosted_harness_launch")
    async def recover(
        self, _input: HostedHarnessLaunchRecoveryInput
    ) -> HostedHarnessLaunchRecoveryOutput:
        return HostedHarnessLaunchRecoveryOutput(state="queued")

    @activity.defn(name="cancel_waiting_hosted_harness_job")
    async def cancel_waiting(
        self, input: HostedHarnessCancelWaitingInput
    ) -> HostedHarnessGatewayOutput:
        return HostedHarnessGatewayOutput(job_id=input.job_id, state="canceled")

    @activity.defn(name="launch_hosted_harness_job")
    async def launch(
        self, _input: HostedHarnessGatewayInput
    ) -> HostedHarnessLaunchOutput:
        info = activity.info()
        self.calls += 1
        self.timeout = info.heartbeat_timeout
        if self.calls == 1:
            # No response or further heartbeat after dispatch, just as on worker death.
            activity.heartbeat()
            activity.raise_complete_async()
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
            activities=[
                activities.acquire,
                activities.recover,
                activities.cancel_waiting,
                activities.launch,
                activities.poll,
            ],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            result = await env.client.execute_workflow(
                HostedHarnessGatewayWorkflow.run,
                HostedHarnessGatewayInput("job", "https://example.test", 2, 1, 2),
                id=f"dead-launch-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
                execution_timeout=timedelta(minutes=5),
            )
    assert result.state == "completed"
    assert activities.timeout == timedelta(
        seconds=gateway.HOSTED_HARNESS_LAUNCH_HEARTBEAT_TIMEOUT_SECONDS
    )
    assert activities.calls == 2


class FailedLaunchActivities:
    def __init__(self) -> None:
        self.launch_calls = 0
        self.recover_calls = 0
        self.recorded_job_id = None

    @activity.defn(name="acquire_hosted_harness_slot")
    async def acquire(
        self, _input: HostedHarnessSlotAcquireInput
    ) -> HostedHarnessSlotAcquireOutput:
        return HostedHarnessSlotAcquireOutput(admitted=True, slot_id="slot-fail")

    @activity.defn(name="recover_or_release_hosted_harness_launch")
    async def recover(
        self, _input: HostedHarnessLaunchRecoveryInput
    ) -> HostedHarnessLaunchRecoveryOutput:
        self.recover_calls += 1
        return HostedHarnessLaunchRecoveryOutput(state="queued")

    @activity.defn(name="cancel_waiting_hosted_harness_job")
    async def cancel_waiting(
        self, input: HostedHarnessCancelWaitingInput
    ) -> HostedHarnessGatewayOutput:
        return HostedHarnessGatewayOutput(job_id=input.job_id, state="canceled")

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
            activities=[
                activities.acquire,
                activities.recover,
                activities.cancel_waiting,
                activities.launch,
                activities.record,
            ],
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
            activities=[
                activities.acquire,
                activities.recover,
                activities.cancel_waiting,
                activities.launch,
                activities.record,
                activities.poll,
            ],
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

    @activity.defn(name="acquire_hosted_harness_slot")
    async def acquire(
        self, _input: HostedHarnessSlotAcquireInput
    ) -> HostedHarnessSlotAcquireOutput:
        return HostedHarnessSlotAcquireOutput(admitted=True, slot_id="slot-superseded")

    @activity.defn(name="recover_or_release_hosted_harness_launch")
    async def recover(
        self, _input: HostedHarnessLaunchRecoveryInput
    ) -> HostedHarnessLaunchRecoveryOutput:
        return HostedHarnessLaunchRecoveryOutput(state="queued")

    @activity.defn(name="cancel_waiting_hosted_harness_job")
    async def cancel_waiting(
        self, input: HostedHarnessCancelWaitingInput
    ) -> HostedHarnessGatewayOutput:
        return HostedHarnessGatewayOutput(job_id=input.job_id, state="canceled")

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
            activities=[
                activities.acquire,
                activities.recover,
                activities.cancel_waiting,
                activities.launch,
                activities.record,
            ],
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
    def __init__(self, *, settle_on=9, retry_on=(), after_turn=None, on_launch=None):
        self.settle_on = settle_on
        self.retry_on = retry_on
        self.after_turn = after_turn
        self.on_launch = on_launch
        self.launches = 0
        self.turns: list[tuple[str, str, str]] = []

    @activity.defn(name="acquire_hosted_harness_slot")
    async def acquire(
        self, _input: HostedHarnessSlotAcquireInput
    ) -> HostedHarnessSlotAcquireOutput:
        return HostedHarnessSlotAcquireOutput(admitted=True, slot_id="slot-long")

    @activity.defn(name="recover_or_release_hosted_harness_launch")
    async def recover(
        self, _input: HostedHarnessLaunchRecoveryInput
    ) -> HostedHarnessLaunchRecoveryOutput:
        return HostedHarnessLaunchRecoveryOutput(state="queued")

    @activity.defn(name="cancel_waiting_hosted_harness_job")
    async def cancel_waiting(
        self, input: HostedHarnessCancelWaitingInput
    ) -> HostedHarnessGatewayOutput:
        return HostedHarnessGatewayOutput(job_id=input.job_id, state="canceled")

    @activity.defn(name="launch_hosted_harness_job")
    async def launch(self, _: HostedHarnessGatewayInput) -> HostedHarnessLaunchOutput:
        self.launches += 1
        if self.on_launch is not None:
            await self.on_launch()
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
            acts.on_launch = lambda: handle.signal(HostedHarnessGatewayWorkflow.cancel)
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[HostedHarnessGatewayWorkflow],
            activities=[
                acts.acquire,
                acts.recover,
                acts.cancel_waiting,
                acts.launch,
                acts.poll,
                acts.cancel,
            ],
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


class AdmissionScenarioActivities:
    def __init__(
        self,
        *,
        wait_turns: int = 0,
        rate_limit_deferrals: int = 0,
        launch_failures_by_call: set[int] | None = None,
        retry_after_attempt_one: bool = False,
    ) -> None:
        self.wait_turns = wait_turns
        self.rate_limit_deferrals = rate_limit_deferrals
        self.launch_failures_by_call = set(launch_failures_by_call or ())
        self.retry_after_attempt_one = retry_after_attempt_one
        self.acquire_calls = 0
        self.launch_calls = 0
        self.recover_calls = 0
        self.record_calls = 0
        self.cancel_waiting_calls = 0
        self.acquire_run_ids: list[str] = []
        self.poll_calls = 0

    @activity.defn(name="acquire_hosted_harness_slot")
    async def acquire(
        self, _input: HostedHarnessSlotAcquireInput
    ) -> HostedHarnessSlotAcquireOutput:
        self.acquire_calls += 1
        self.acquire_run_ids.append(activity.info().workflow_run_id)
        if self.acquire_calls <= self.wait_turns:
            return HostedHarnessSlotAcquireOutput(
                admitted=False,
                retry_after_seconds=2.0,
            )
        return HostedHarnessSlotAcquireOutput(
            admitted=True, slot_id=f"slot-{self.acquire_calls}"
        )

    @activity.defn(name="launch_hosted_harness_job")
    async def launch(
        self, input: HostedHarnessGatewayInput
    ) -> HostedHarnessLaunchOutput:
        assert input.supports_capacity_deferral is True
        self.launch_calls += 1
        if self.launch_calls <= self.rate_limit_deferrals:
            return HostedHarnessLaunchOutput(
                attempt_id=None,
                capacity_deferred=True,
                retry_after_seconds=2.0,
            )
        if self.launch_calls in self.launch_failures_by_call:
            raise ApplicationError("transient sandbox error")
        return HostedHarnessLaunchOutput(attempt_id=f"attempt-{self.launch_calls}")

    @activity.defn(name="recover_or_release_hosted_harness_launch")
    async def recover(
        self, _input: HostedHarnessLaunchRecoveryInput
    ) -> HostedHarnessLaunchRecoveryOutput:
        self.recover_calls += 1
        return HostedHarnessLaunchRecoveryOutput(state="queued")

    @activity.defn(name="record_hosted_harness_launch_failure")
    async def record(
        self, _input: HostedHarnessLaunchFailureInput
    ) -> HostedHarnessLaunchRecoveryOutput:
        self.record_calls += 1
        return HostedHarnessLaunchRecoveryOutput(state="failed")

    @activity.defn(name="cancel_waiting_hosted_harness_job")
    async def cancel_waiting(
        self, input: HostedHarnessCancelWaitingInput
    ) -> HostedHarnessGatewayOutput:
        self.cancel_waiting_calls += 1
        return HostedHarnessGatewayOutput(job_id=input.job_id, state="canceled")

    @activity.defn(name="poll_hosted_harness_attempt")
    async def poll(self, _input: HostedHarnessAttemptInput) -> HostedHarnessPollOutput:
        self.poll_calls += 1
        if self.retry_after_attempt_one and self.poll_calls == 1:
            return HostedHarnessPollOutput(
                done=False, state="retry_wait", retryable=True
            )
        return HostedHarnessPollOutput(done=True, state="completed")

    @activity.defn(name="cancel_hosted_harness_attempt")
    async def cancel(
        self, _input: HostedHarnessAttemptInput
    ) -> HostedHarnessPollOutput:
        return HostedHarnessPollOutput(done=True, state="canceled")

    def all(self):
        return [
            self.acquire,
            self.launch,
            self.recover,
            self.record,
            self.cancel_waiting,
            self.poll,
            self.cancel,
        ]


@pytest.mark.asyncio
async def test_capacity_wait_and_429_deferral_do_not_burn_infrastructure_attempts(
    temporal_test_server_options,
):
    acts = AdmissionScenarioActivities(wait_turns=2, rate_limit_deferrals=5)
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[HostedHarnessGatewayWorkflow],
            activities=acts.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                HostedHarnessGatewayWorkflow.run,
                HostedHarnessGatewayInput(
                    job_id="job-429-defer",
                    endpoint_base_url="https://example.test",
                    max_infrastructure_attempts=2,
                    initial_backoff_seconds=1,
                    max_backoff_seconds=2,
                ),
                id=f"hosted-429-defer-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            result = await handle.result()
            history = await handle.fetch_history()

    assert result.state == "completed"
    assert acts.acquire_calls == 8
    assert acts.launch_calls == 6
    assert acts.record_calls == 0

    await Replayer(
        workflows=[HostedHarnessGatewayWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ).replay_workflow(history)


@pytest.mark.asyncio
async def test_retry_wait_resets_pre_attempt_failure_counter(
    temporal_test_server_options,
):
    # Launch #1 fails (counter=1 < 2), #2 succeeds -> attempt 1 returns retry_wait
    # (counter resets to 0!), #3 fails (counter=1 < 2), #4 succeeds and completes.
    acts = AdmissionScenarioActivities(
        launch_failures_by_call={1, 3},
        retry_after_attempt_one=True,
    )
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[HostedHarnessGatewayWorkflow],
            activities=acts.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            result = await env.client.execute_workflow(
                HostedHarnessGatewayWorkflow.run,
                HostedHarnessGatewayInput(
                    job_id="job-reset-counter",
                    endpoint_base_url="https://example.test",
                    max_infrastructure_attempts=2,
                    initial_backoff_seconds=1,
                    max_backoff_seconds=2,
                ),
                id=f"hosted-reset-counter-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )

    assert result.state == "completed"
    assert acts.launch_calls == 4
    assert acts.recover_calls == 2
    assert acts.record_calls == 0


@pytest.mark.asyncio
async def test_cancel_while_waiting_for_capacity_creates_zero_sandboxes(
    temporal_test_server_options,
):
    acts = AdmissionScenarioActivities(wait_turns=20)
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        handle = await env.client.start_workflow(
            HostedHarnessGatewayWorkflow.run,
            HostedHarnessGatewayInput(
                job_id="job-cancel-wait",
                endpoint_base_url="https://example.test",
                max_infrastructure_attempts=2,
                initial_backoff_seconds=1,
                max_backoff_seconds=2,
            ),
            id=f"hosted-cancel-wait-{uuid.uuid4()}",
            task_queue=QUEUE_RUNNER,
        )
        await handle.signal(HostedHarnessGatewayWorkflow.cancel)
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[HostedHarnessGatewayWorkflow],
            activities=acts.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            result = await handle.result()

    assert result.state == "canceled"
    assert acts.launch_calls == 0
    assert acts.cancel_waiting_calls == 1


@pytest.mark.asyncio
async def test_capacity_wait_rollover_continues_as_new_with_none_attempt_id(
    temporal_test_server_options, monkeypatch
):
    monkeypatch.setattr(gateway, "_MAX_WAIT_TURNS", 2, raising=False)
    acts = AdmissionScenarioActivities(wait_turns=4)
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[HostedHarnessGatewayWorkflow],
            activities=acts.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            result = await env.client.execute_workflow(
                HostedHarnessGatewayWorkflow.run,
                HostedHarnessGatewayInput(
                    job_id="job-wait-rollover",
                    endpoint_base_url="https://example.test",
                    max_infrastructure_attempts=2,
                    initial_backoff_seconds=1,
                    max_backoff_seconds=2,
                ),
                id=f"hosted-wait-rollover-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )

    assert result.state == "completed"
    assert acts.launch_calls == 1
    assert len(set(acts.acquire_run_ids)) > 1


@workflow.defn(name="HostedHarnessGatewayWorkflow")
class _LegacyPrePatchGatewayWorkflow:
    """Reproduces the exact pre-admission command sequence for Replayer verification."""

    def __init__(self) -> None:
        self.cancel_requested = False

    @workflow.signal
    def cancel(self) -> None:
        self.cancel_requested = True

    @workflow.run
    async def run(self, input: HostedHarnessGatewayInput) -> HostedHarnessGatewayOutput:
        from datetime import timedelta

        from temporalio.common import RetryPolicy

        launched = await workflow.execute_activity(
            "launch_hosted_harness_job",
            input,
            task_queue=QUEUE_RUNNER,
            start_to_close_timeout=timedelta(minutes=45),
            retry_policy=RetryPolicy(
                maximum_attempts=input.max_infrastructure_attempts,
                initial_interval=timedelta(seconds=1),
                maximum_interval=timedelta(seconds=15),
            ),
            result_type=HostedHarnessLaunchOutput,
        )
        outcome = await workflow.execute_activity(
            "poll_hosted_harness_attempt",
            HostedHarnessAttemptInput(attempt_id=launched.attempt_id),
            task_queue=QUEUE_RUNNER,
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=RetryPolicy(
                maximum_attempts=3,
                initial_interval=timedelta(seconds=1),
                maximum_interval=timedelta(seconds=15),
            ),
            result_type=HostedHarnessPollOutput,
        )
        return HostedHarnessGatewayOutput(job_id=input.job_id, state=outcome.state)


@pytest.mark.asyncio
async def test_replayer_accepts_pre_patch_gateway_history(
    temporal_test_server_options,
):
    acts = TransientPollActivities()
    acts.poll_calls = 3  # Settle on first poll.
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[_LegacyPrePatchGatewayWorkflow],
            activities=[acts.launch, acts.poll],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                _LegacyPrePatchGatewayWorkflow.run,
                HostedHarnessGatewayInput(
                    job_id="job-pre-patch",
                    endpoint_base_url="https://example.test",
                    max_infrastructure_attempts=2,
                    initial_backoff_seconds=1,
                    max_backoff_seconds=2,
                ),
                id=f"hosted-pre-patch-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            result = await handle.result()
            pre_patch_history = await handle.fetch_history()

    assert result.state == "completed"
    await Replayer(
        workflows=[HostedHarnessGatewayWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ).replay_workflow(pre_patch_history)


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

    @activity.defn(name="acquire_hosted_harness_slot")
    async def acquire(
        self, _input: HostedHarnessSlotAcquireInput
    ) -> HostedHarnessSlotAcquireOutput:
        return HostedHarnessSlotAcquireOutput(admitted=True, slot_id="slot-cert-wait")

    @activity.defn(name="recover_or_release_hosted_harness_launch")
    async def recover(
        self, _input: HostedHarnessLaunchRecoveryInput
    ) -> HostedHarnessLaunchRecoveryOutput:
        return HostedHarnessLaunchRecoveryOutput(state="queued")

    @activity.defn(name="cancel_waiting_hosted_harness_job")
    async def cancel_waiting(
        self, _input: HostedHarnessCancelWaitingInput
    ) -> HostedHarnessGatewayOutput:
        return HostedHarnessGatewayOutput(job_id=_input.job_id, state="canceled")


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
            activities=[
                acts.acquire,
                acts.recover,
                acts.cancel_waiting,
                acts.launch,
                acts.poll,
                acts.record,
            ],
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
            activities=[
                acts.acquire,
                acts.recover,
                acts.cancel_waiting,
                acts.launch,
                acts.poll,
                acts.record,
            ],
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
async def test_split_queues_route_sibling_cert_cancel_recovery_to_poll_queue(
    temporal_test_server_options,
):
    from simulate.temporal.constants import QUEUE_RUNNER_LAUNCH, QUEUE_RUNNER_POLL

    first_wait_entered = asyncio.Event()
    seen: list[tuple[str, str]] = []

    class SplitCancelDuringWaitActivities(CertifyWaitActivities):
        @activity.defn(name="launch_hosted_harness_job")
        async def launch(
            self, _input: HostedHarnessGatewayInput
        ) -> HostedHarnessLaunchOutput:
            self.launch_calls += 1
            seen.append(("launch", activity.info().task_queue))
            first_wait_entered.set()
            return HostedHarnessLaunchOutput(wait_seconds=60.0)

        @activity.defn(name="record_hosted_harness_launch_failure")
        async def record(
            self, input: HostedHarnessLaunchFailureInput
        ) -> HostedHarnessLaunchRecoveryOutput:
            seen.append(("record_launch_failure", activity.info().task_queue))
            return await super().record(input)

    acts = SplitCancelDuringWaitActivities()
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with (
            Worker(
                env.client,
                task_queue=QUEUE_RUNNER_LAUNCH,
                workflows=[],
                activities=[acts.launch],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ),
            Worker(
                env.client,
                task_queue=QUEUE_RUNNER_POLL,
                workflows=[HostedHarnessGatewayWorkflow],
                activities=[
                    acts.acquire,
                    acts.recover,
                    acts.cancel_waiting,
                    acts.poll,
                    acts.record,
                ],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ),
        ):
            handle = await env.client.start_workflow(
                HostedHarnessGatewayWorkflow.run,
                HostedHarnessGatewayInput(
                    job_id="job-cert-wait-split-cancel",
                    endpoint_base_url="https://example.test",
                    max_infrastructure_attempts=2,
                    initial_backoff_seconds=1,
                    max_backoff_seconds=2,
                    launch_task_queue=QUEUE_RUNNER_LAUNCH,
                    poll_task_queue=QUEUE_RUNNER_POLL,
                ),
                id=f"hosted-cert-wait-split-cancel-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER_POLL,
            )
            await asyncio.wait_for(first_wait_entered.wait(), timeout=15)
            await handle.signal(HostedHarnessGatewayWorkflow.cancel)
            result = await asyncio.wait_for(handle.result(), timeout=30)

    assert result == HostedHarnessGatewayOutput(
        "job-cert-wait-split-cancel", "canceled"
    )
    assert seen == [
        ("launch", QUEUE_RUNNER_LAUNCH),
        ("record_launch_failure", QUEUE_RUNNER_POLL),
    ]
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
            activities=[
                acts.acquire,
                acts.recover,
                acts.cancel_waiting,
                acts.launch,
                acts.poll,
                acts.record,
            ],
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


@workflow.defn(name="HostedHarnessGatewayWorkflow")
class _PreHeartbeatAdmissionGatewayWorkflow:
    """Matches Commit 1 admission history before the launch-heartbeat patch was added."""

    @workflow.run
    async def run(self, input: HostedHarnessGatewayInput) -> HostedHarnessGatewayOutput:
        from dataclasses import replace
        from datetime import timedelta

        from temporalio.common import RetryPolicy

        assert workflow.patched("hosted-harness-sandbox-admission-v1")
        acquired = await workflow.execute_activity(
            "acquire_hosted_harness_slot",
            HostedHarnessSlotAcquireInput(job_id=input.job_id),
            task_queue=QUEUE_RUNNER,
            start_to_close_timeout=timedelta(minutes=1),
            retry_policy=RetryPolicy(maximum_attempts=3),
            result_type=HostedHarnessSlotAcquireOutput,
        )
        launched = await workflow.execute_activity(
            "launch_hosted_harness_job",
            replace(
                input,
                supports_capacity_deferral=True,
                slot_id=acquired.slot_id,
            ),
            task_queue=QUEUE_RUNNER,
            start_to_close_timeout=timedelta(minutes=45),
            retry_policy=RetryPolicy(maximum_attempts=1),
            result_type=HostedHarnessLaunchOutput,
        )
        outcome = await workflow.execute_activity(
            "poll_hosted_harness_attempt",
            HostedHarnessAttemptInput(attempt_id=launched.attempt_id),
            task_queue=QUEUE_RUNNER,
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=RetryPolicy(
                maximum_attempts=3,
                initial_interval=timedelta(seconds=1),
                maximum_interval=timedelta(seconds=15),
            ),
            result_type=HostedHarnessPollOutput,
        )
        return HostedHarnessGatewayOutput(job_id=input.job_id, state=outcome.state)


@pytest.mark.asyncio
async def test_launch_activity_sets_heartbeat_and_replays_pre_heartbeat_admission_history(
    temporal_test_server_options,
):
    from temporalio.worker import Replayer

    pre_acts = AdmissionScenarioActivities()
    acts = AdmissionScenarioActivities()
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[_PreHeartbeatAdmissionGatewayWorkflow],
            activities=pre_acts.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            pre_handle = await env.client.start_workflow(
                _PreHeartbeatAdmissionGatewayWorkflow.run,
                HostedHarnessGatewayInput(
                    job_id="job-pre-hb-admission",
                    endpoint_base_url="https://example.test",
                    max_infrastructure_attempts=2,
                    initial_backoff_seconds=1,
                    max_backoff_seconds=2,
                ),
                id=f"hosted-pre-hb-admission-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            pre_result = await asyncio.wait_for(pre_handle.result(), timeout=30)
            pre_hb_history = await pre_handle.fetch_history()

        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[HostedHarnessGatewayWorkflow],
            activities=acts.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                HostedHarnessGatewayWorkflow.run,
                HostedHarnessGatewayInput(
                    job_id="job-launch-hb",
                    endpoint_base_url="https://example.test",
                    max_infrastructure_attempts=2,
                    initial_backoff_seconds=1,
                    max_backoff_seconds=2,
                ),
                id=f"hosted-launch-hb-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            result = await asyncio.wait_for(handle.result(), timeout=30)
            history = await handle.fetch_history()

    assert pre_result.state == "completed"
    pre_launch_scheduled = [
        event.activity_task_scheduled_event_attributes
        for event in pre_hb_history.events
        if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
        and event.activity_task_scheduled_event_attributes.activity_type.name
        == "launch_hosted_harness_job"
    ]
    assert len(pre_launch_scheduled) == 1
    assert pre_launch_scheduled[0].heartbeat_timeout.seconds == 0

    assert result.state == "completed"
    launch_scheduled = [
        event.activity_task_scheduled_event_attributes
        for event in history.events
        if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
        and event.activity_task_scheduled_event_attributes.activity_type.name
        == "launch_hosted_harness_job"
    ]
    assert len(launch_scheduled) == 1
    assert launch_scheduled[0].heartbeat_timeout.seconds == 120

    replayer = Replayer(
        workflows=[HostedHarnessGatewayWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
    )
    await replayer.replay_workflow(pre_hb_history)
    await replayer.replay_workflow(history)


@pytest.mark.asyncio
async def test_split_queues_route_launch_and_poll_activities_independently(
    temporal_test_server_options,
):
    from simulate.temporal.constants import QUEUE_RUNNER_LAUNCH, QUEUE_RUNNER_POLL

    seen: list[tuple[str, str]] = []
    seen_heartbeat_timeout = []

    @activity.defn(name="acquire_hosted_harness_slot")
    async def acquire_act(
        _input: HostedHarnessSlotAcquireInput,
    ) -> HostedHarnessSlotAcquireOutput:
        seen.append(("acquire", activity.info().task_queue))
        return HostedHarnessSlotAcquireOutput(admitted=True, slot_id="slot-split-1")

    @activity.defn(name="launch_hosted_harness_job")
    async def launch_act(
        _input: HostedHarnessGatewayInput,
    ) -> HostedHarnessLaunchOutput:
        seen.append(("launch", activity.info().task_queue))
        seen_heartbeat_timeout.append(activity.info().heartbeat_timeout)
        return HostedHarnessLaunchOutput(attempt_id="attempt-split-1")

    @activity.defn(name="poll_hosted_harness_attempt")
    async def poll_act(_input: HostedHarnessAttemptInput) -> HostedHarnessPollOutput:
        seen.append(("poll", activity.info().task_queue))
        return HostedHarnessPollOutput(done=True, state="completed")

    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with (
            Worker(
                env.client,
                task_queue=QUEUE_RUNNER_LAUNCH,
                workflows=[],
                activities=[launch_act],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ),
            Worker(
                env.client,
                task_queue=QUEUE_RUNNER_POLL,
                workflows=[HostedHarnessGatewayWorkflow],
                activities=[acquire_act, poll_act],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ),
        ):
            result = await env.client.execute_workflow(
                HostedHarnessGatewayWorkflow.run,
                HostedHarnessGatewayInput(
                    job_id="job-split",
                    endpoint_base_url="https://example.test",
                    max_infrastructure_attempts=2,
                    initial_backoff_seconds=1,
                    max_backoff_seconds=2,
                    launch_task_queue=QUEUE_RUNNER_LAUNCH,
                    poll_task_queue=QUEUE_RUNNER_POLL,
                ),
                id=f"hosted-split-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER_POLL,
            )

    assert result == HostedHarnessGatewayOutput(job_id="job-split", state="completed")
    assert seen == [
        ("acquire", QUEUE_RUNNER_POLL),
        ("launch", QUEUE_RUNNER_LAUNCH),
        ("poll", QUEUE_RUNNER_POLL),
    ]
    assert seen_heartbeat_timeout == [timedelta(seconds=120)]


@pytest.mark.asyncio
async def test_quiet_guest_poll_backoff_resets_and_rollover_state(
    temporal_test_server_options, monkeypatch
):
    responses = [
        HostedHarnessPollOutput(
            done=False, state="running", active=True, event_watermark=1
        ),
        HostedHarnessPollOutput(
            done=False, state="running", active=False, event_watermark=1
        ),
        HostedHarnessPollOutput(
            done=False, state="running", active=False, event_watermark=1
        ),
        HostedHarnessPollOutput(
            done=False, state="running", active=False, event_watermark=1
        ),
        HostedHarnessPollOutput(
            done=False, state="running", active=False, event_watermark=1
        ),
        HostedHarnessPollOutput(
            done=False, state="running", active=True, event_watermark=1
        ),
        HostedHarnessPollOutput(
            done=False, state="running", active=False, event_watermark=2
        ),
        HostedHarnessPollOutput(
            done=False, state="finalizing", active=False, event_watermark=2
        ),
        HostedHarnessPollOutput(
            done=True, state="completed", active=True, event_watermark=2
        ),
    ]

    @activity.defn(name="acquire_hosted_harness_slot")
    async def acquire_act(
        _input: HostedHarnessSlotAcquireInput,
    ) -> HostedHarnessSlotAcquireOutput:
        return HostedHarnessSlotAcquireOutput(admitted=True, slot_id="slot-backoff")

    @activity.defn(name="launch_hosted_harness_job")
    async def launch_act(
        _input: HostedHarnessGatewayInput,
    ) -> HostedHarnessLaunchOutput:
        return HostedHarnessLaunchOutput(attempt_id="attempt-backoff")

    @activity.defn(name="poll_hosted_harness_attempt")
    async def poll_act(_input: HostedHarnessAttemptInput) -> HostedHarnessPollOutput:
        return responses.pop(0)

    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[HostedHarnessGatewayWorkflow],
            activities=[acquire_act, launch_act, poll_act],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                HostedHarnessGatewayWorkflow.run,
                HostedHarnessGatewayInput(
                    job_id="job-backoff",
                    endpoint_base_url="https://example.test",
                    max_infrastructure_attempts=2,
                    initial_backoff_seconds=1,
                    max_backoff_seconds=2,
                ),
                id=f"hosted-backoff-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            result = await handle.result()
            history = await handle.fetch_history()

    assert result.state == "completed"
    timers = [
        event.timer_started_event_attributes.start_to_fire_timeout.seconds
        for event in history.events
        if event.event_type == EventType.EVENT_TYPE_TIMER_STARTED
    ]
    assert timers == [15, 15, 30, 60, 60, 15, 15, 15]

    monkeypatch.setattr(gateway, "_MAX_POLL_TURNS", 3, raising=False)
    rollover_responses = [
        HostedHarnessPollOutput(
            done=False, state="running", active=False, event_watermark=1
        ),
        HostedHarnessPollOutput(
            done=False, state="running", active=False, event_watermark=1
        ),
        HostedHarnessPollOutput(
            done=False, state="running", active=False, event_watermark=1
        ),
        HostedHarnessPollOutput(
            done=False, state="running", active=False, event_watermark=1
        ),
        HostedHarnessPollOutput(
            done=True, state="completed", active=True, event_watermark=1
        ),
    ]

    @activity.defn(name="poll_hosted_harness_attempt")
    async def rollover_poll_act(
        _input: HostedHarnessAttemptInput,
    ) -> HostedHarnessPollOutput:
        return rollover_responses.pop(0)

    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[HostedHarnessGatewayWorkflow],
            activities=[acquire_act, launch_act, rollover_poll_act],
            workflow_runner=UnsandboxedWorkflowRunner(),
            max_cached_workflows=0,
        ):
            handle = await env.client.start_workflow(
                HostedHarnessGatewayWorkflow.run,
                HostedHarnessGatewayInput(
                    job_id="job-backoff-rollover",
                    endpoint_base_url="https://example.test",
                    max_infrastructure_attempts=2,
                    initial_backoff_seconds=1,
                    max_backoff_seconds=2,
                ),
                id=f"hosted-backoff-rollover-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            result = await handle.result()
            last_run_history = await handle.fetch_history()

    assert result.state == "completed"
    last_timers = [
        event.timer_started_event_attributes.start_to_fire_timeout.seconds
        for event in last_run_history.events
        if event.event_type == EventType.EVENT_TYPE_TIMER_STARTED
    ]
    # After 3 quiet polls before continue_as_new (15 -> 30 -> 60), the resumed run stays at 60s.
    assert last_timers == [60]


@pytest.mark.asyncio
async def test_cancel_wakes_quiet_backoff_immediately_and_cancel_retry_sleeps(
    temporal_test_server_options,
):
    poll_count = 0
    cancel_count = 0
    entered_long_wait = asyncio.Event()

    @activity.defn(name="acquire_hosted_harness_slot")
    async def acquire_act(
        _input: HostedHarnessSlotAcquireInput,
    ) -> HostedHarnessSlotAcquireOutput:
        return HostedHarnessSlotAcquireOutput(admitted=True, slot_id="slot-cancel-wake")

    @activity.defn(name="launch_hosted_harness_job")
    async def launch_act(
        _input: HostedHarnessGatewayInput,
    ) -> HostedHarnessLaunchOutput:
        return HostedHarnessLaunchOutput(attempt_id="attempt-cancel-wake")

    @activity.defn(name="poll_hosted_harness_attempt")
    async def poll_act(_input: HostedHarnessAttemptInput) -> HostedHarnessPollOutput:
        nonlocal poll_count
        poll_count += 1
        if poll_count == 3:
            entered_long_wait.set()
        return HostedHarnessPollOutput(done=False, state="running", active=False)

    @activity.defn(name="cancel_hosted_harness_attempt")
    async def cancel_act(_input: HostedHarnessAttemptInput) -> HostedHarnessPollOutput:
        nonlocal cancel_count
        cancel_count += 1
        if cancel_count == 1:
            return HostedHarnessPollOutput(done=False, state="cleaning_up")
        return HostedHarnessPollOutput(done=True, state="canceled")

    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[HostedHarnessGatewayWorkflow],
            activities=[acquire_act, launch_act, poll_act, cancel_act],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                HostedHarnessGatewayWorkflow.run,
                HostedHarnessGatewayInput(
                    job_id="job-cancel-wake",
                    endpoint_base_url="https://example.test",
                    max_infrastructure_attempts=2,
                    initial_backoff_seconds=1,
                    max_backoff_seconds=2,
                ),
                id=f"hosted-cancel-wake-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            # Wait for each poll to register its timer before advancing virtual time.
            while poll_count < 1:
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)
            await env.sleep(timedelta(seconds=16))
            while poll_count < 2:
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)
            # Second quiet poll backs off to 30s before the third poll enters the 60s wait.
            await env.sleep(timedelta(seconds=31))
            await asyncio.wait_for(entered_long_wait.wait(), timeout=10)
            await asyncio.sleep(0.05)
            await handle.signal(HostedHarnessGatewayWorkflow.cancel)
            result = await asyncio.wait_for(handle.result(), timeout=30)
            history = await handle.fetch_history()

    assert result == HostedHarnessGatewayOutput(
        job_id="job-cancel-wake", state="canceled"
    )
    assert cancel_count == 2
    canceled_timers = [
        event
        for event in history.events
        if event.event_type == EventType.EVENT_TYPE_TIMER_CANCELED
    ]
    assert len(canceled_timers) >= 1
    timer_durations = [
        event.timer_started_event_attributes.start_to_fire_timeout.seconds
        for event in history.events
        if event.event_type == EventType.EVENT_TYPE_TIMER_STARTED
    ]
    # Final timer is the 15s sleep inside the cancel-pending loop (never a tight 0ms loop).
    assert timer_durations[-1] == 15


@workflow.defn(name="HostedHarnessGatewayWorkflow")
class _PreSplitHostedHarnessGatewayWorkflow:
    def __init__(self) -> None:
        self.cancel_requested = False

    @workflow.signal
    def cancel(self) -> None:
        self.cancel_requested = True

    @workflow.run
    async def run(self, input: HostedHarnessGatewayInput) -> HostedHarnessGatewayOutput:
        launched = await workflow.execute_activity(
            "launch_hosted_harness_job",
            input,
            task_queue=QUEUE_RUNNER,
            start_to_close_timeout=timedelta(minutes=45),
            retry_policy=RetryPolicy(
                maximum_attempts=input.max_infrastructure_attempts,
                initial_interval=timedelta(seconds=1),
                maximum_interval=timedelta(seconds=15),
            ),
            result_type=HostedHarnessLaunchOutput,
        )
        attempt_input = HostedHarnessAttemptInput(attempt_id=launched.attempt_id)
        while True:
            if self.cancel_requested:
                outcome = await workflow.execute_activity(
                    "cancel_hosted_harness_attempt",
                    attempt_input,
                    task_queue=QUEUE_RUNNER,
                    start_to_close_timeout=timedelta(minutes=4),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                    result_type=HostedHarnessPollOutput,
                )
                if outcome.done:
                    return HostedHarnessGatewayOutput(
                        job_id=input.job_id, state=outcome.state
                    )
                await workflow.sleep(timedelta(seconds=15))
                continue
            try:
                outcome = await workflow.execute_activity(
                    "poll_hosted_harness_attempt",
                    attempt_input,
                    task_queue=QUEUE_RUNNER,
                    start_to_close_timeout=timedelta(minutes=5),
                    retry_policy=RetryPolicy(
                        maximum_attempts=3,
                        initial_interval=timedelta(seconds=1),
                        maximum_interval=timedelta(seconds=15),
                    ),
                    result_type=HostedHarnessPollOutput,
                )
            except ActivityError:
                await workflow.sleep(timedelta(seconds=15))
                continue
            if outcome.done:
                return HostedHarnessGatewayOutput(
                    job_id=input.job_id, state=outcome.state
                )
            await workflow.sleep(timedelta(seconds=15))


@pytest.mark.asyncio
async def test_pre_split_histories_replay_deterministically(
    temporal_test_server_options,
):
    from temporalio.worker import Replayer

    poll_calls = 0

    @activity.defn(name="launch_hosted_harness_job")
    async def launch_act(
        _input: HostedHarnessGatewayInput,
    ) -> HostedHarnessLaunchOutput:
        return HostedHarnessLaunchOutput(attempt_id="attempt-legacy")

    @activity.defn(name="poll_hosted_harness_attempt")
    async def poll_normal(_input: HostedHarnessAttemptInput) -> HostedHarnessPollOutput:
        nonlocal poll_calls
        poll_calls += 1
        if poll_calls < 3:
            return HostedHarnessPollOutput(done=False, state="running")
        return HostedHarnessPollOutput(done=True, state="completed")

    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[_PreSplitHostedHarnessGatewayWorkflow],
            activities=[launch_act, poll_normal],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                _PreSplitHostedHarnessGatewayWorkflow.run,
                HostedHarnessGatewayInput(
                    job_id="job-legacy-normal",
                    endpoint_base_url="https://example.test",
                    max_infrastructure_attempts=2,
                    initial_backoff_seconds=1,
                    max_backoff_seconds=2,
                ),
                id=f"hosted-legacy-normal-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            await handle.result()
            normal_history = await handle.fetch_history()

    err_calls = 0

    @activity.defn(name="poll_hosted_harness_attempt")
    async def poll_fails_then_canceled(
        _input: HostedHarnessAttemptInput,
    ) -> HostedHarnessPollOutput:
        nonlocal err_calls
        err_calls += 1
        raise ApplicationError("temporary timeout", non_retryable=True)

    @activity.defn(name="cancel_hosted_harness_attempt")
    async def cancel_act(_input: HostedHarnessAttemptInput) -> HostedHarnessPollOutput:
        return HostedHarnessPollOutput(done=True, state="canceled")

    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[_PreSplitHostedHarnessGatewayWorkflow],
            activities=[launch_act, poll_fails_then_canceled, cancel_act],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                _PreSplitHostedHarnessGatewayWorkflow.run,
                HostedHarnessGatewayInput(
                    job_id="job-legacy-error-cancel",
                    endpoint_base_url="https://example.test",
                    max_infrastructure_attempts=2,
                    initial_backoff_seconds=1,
                    max_backoff_seconds=2,
                ),
                id=f"hosted-legacy-err-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            while err_calls < 1:
                await asyncio.sleep(0.01)
            await handle.signal(_PreSplitHostedHarnessGatewayWorkflow.cancel)
            await handle.result()
            error_cancel_history = await handle.fetch_history()

    replayer = Replayer(
        workflows=[HostedHarnessGatewayWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
    )
    assert (
        await replayer.replay_workflow(normal_history, raise_on_replay_failure=False)
    ).replay_failure is None
    assert (
        await replayer.replay_workflow(
            error_cancel_history, raise_on_replay_failure=False
        )
    ).replay_failure is None


@pytest.mark.asyncio
async def test_client_starts_gateway_workflow_on_configured_poll_queue_with_launch_queue(
    settings, monkeypatch
):
    from simulate.temporal import client as simulate_client
    from simulate.temporal.constants import QUEUE_RUNNER_LAUNCH, QUEUE_RUNNER_POLL

    captured = {}

    class _FakeClient:
        async def start_workflow(self, workflow_run, arg, **kwargs):
            captured["workflow_run"] = workflow_run
            captured["arg"] = arg
            captured["kwargs"] = kwargs

    async def _get_client():
        return _FakeClient()

    monkeypatch.setattr("tfc.temporal.common.client.get_client", _get_client)
    settings.SIMULATION_RUNNER_LAUNCH_TASK_QUEUE = QUEUE_RUNNER_LAUNCH
    settings.SIMULATION_RUNNER_POLL_TASK_QUEUE = QUEUE_RUNNER_POLL

    workflow_id = await simulate_client._start_hosted_harness_gateway_workflow_async(
        job_id="job-client-split",
        endpoint_base_url="https://example.test",
        max_infrastructure_attempts=3,
        initial_backoff_seconds=1.0,
        max_backoff_seconds=10.0,
    )

    assert workflow_id == "hosted-harness-job-client-split"
    assert captured["kwargs"]["task_queue"] == QUEUE_RUNNER_POLL
    assert captured["arg"].launch_task_queue == QUEUE_RUNNER_LAUNCH
    assert captured["arg"].poll_task_queue == QUEUE_RUNNER_POLL
