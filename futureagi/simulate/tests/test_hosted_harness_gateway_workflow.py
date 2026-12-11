import asyncio
import uuid
from datetime import timedelta

import pytest
from temporalio import activity, workflow
from temporalio.api.enums.v1 import EventType
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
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
    def __init__(
        self,
        *,
        settle_on=9,
        retry_on=(),
        after_turn=None,
        launch_canceled: bool = False,
    ):
        self.settle_on = settle_on
        self.retry_on = retry_on
        self.after_turn = after_turn
        self.launch_canceled = launch_canceled
        self.launches = 0
        self.turns: list[tuple[str, str, str]] = []

    @activity.defn(name="launch_hosted_harness_job")
    async def launch(self, _: HostedHarnessGatewayInput) -> HostedHarnessLaunchOutput:
        self.launches += 1
        return HostedHarnessLaunchOutput(
            attempt_id=f"attempt-{self.launches}",
            canceled=self.launch_canceled,
        )

    @activity.defn(name="poll_hosted_harness_attempt")
    async def poll(self, input: HostedHarnessAttemptInput) -> HostedHarnessPollOutput:
        return await self._observe("poll", input.attempt_id, "completed")

    @activity.defn(name="cancel_hosted_harness_attempt")
    async def cancel(self, input: HostedHarnessAttemptInput) -> HostedHarnessPollOutput:
        return await self._observe("cancel", input.attempt_id, "canceled")

    async def _observe(self, action, attempt_id, terminal_state):
        self.turns.append((action, attempt_id, activity.info().workflow_run_id))
        turn = len(self.turns)
        if self.after_turn is not None:
            maybe_coro = self.after_turn(turn)
            if asyncio.iscoroutine(maybe_coro):
                await maybe_coro
        if turn in self.retry_on:
            return HostedHarnessPollOutput(
                done=False, state="retry_wait", retryable=True
            )
        done = turn >= self.settle_on
        return HostedHarnessPollOutput(
            done=done, state=terminal_state if done else "pending"
        )


async def _run_long_job(options, acts, *, cancel=False, on_handle=None):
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
        if on_handle is not None:
            on_handle(handle)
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

    cancel = trigger == "cancel"
    acts = LongRunningActivities(launch_canceled=cancel)
    result, _ = await _run_long_job(temporal_test_server_options, acts, cancel=False)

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


@pytest.mark.asyncio
async def test_pre_launch_cancel_skips_launch_and_rolls_over_in_cancel_loop(
    temporal_test_server_options, monkeypatch
):
    monkeypatch.setattr(gateway, "_MAX_POLL_TURNS", 3, raising=False)
    acts = LongRunningActivities(settle_on=7)
    result, _ = await _run_long_job(temporal_test_server_options, acts, cancel=True)

    assert result == HostedHarnessGatewayOutput("job-long", "canceled")
    assert acts.launches == 0
    assert [(action, attempt) for action, attempt, _ in acts.turns] == [
        ("cancel", "")
    ] * 7
    assert len({run_id for _, _, run_id in acts.turns}) > 1


@pytest.mark.asyncio
async def test_cancel_loop_rollover_preserves_cleanup_retry_window(
    temporal_test_server_options, monkeypatch
):
    # Even when continue_as_new rotates every 20 cancel polls, the 30-minute
    # cleanup retry window must NOT reset (30m / 15s = 120 intervals = 121 polls).
    monkeypatch.setattr(gateway, "_MAX_POLL_TURNS", 20, raising=False)
    acts = LongRunningActivities(settle_on=10_000, launch_canceled=True)
    result, _ = await _run_long_job(temporal_test_server_options, acts, cancel=False)

    assert result == HostedHarnessGatewayOutput("job-long", "pending")
    assert acts.launches == 1
    # Temporal's time-skipping server also advances real wall-clock time across
    # 120 gRPC roundtrips + rollovers (~15-30s on Linux runners), so the 30m
    # cutoff can fire at turn 119-121 instead of an exact 121.
    assert 118 <= len(acts.turns) <= 121
    assert all(
        action == "cancel" and attempt == "attempt-1"
        for action, attempt, _ in acts.turns
    )
    assert len({run_id for _, _, run_id in acts.turns}) > 1


@pytest.mark.asyncio
async def test_mid_poll_cancel_signal_rolls_over_and_counts_retry_window_from_first_cancel_turn(
    temporal_test_server_options, monkeypatch
):
    monkeypatch.setattr(gateway, "_MAX_POLL_TURNS", 15, raising=False)
    workflow_handle = None

    def capture_handle(handle):
        nonlocal workflow_handle
        workflow_handle = handle

    async def cancel_after_five_polls(turn: int):
        if turn == 5:
            assert workflow_handle is not None
            await workflow_handle.signal(HostedHarnessGatewayWorkflow.cancel)

    acts = LongRunningActivities(settle_on=10_000, after_turn=cancel_after_five_polls)
    result, _ = await _run_long_job(
        temporal_test_server_options,
        acts,
        cancel=False,
        on_handle=capture_handle,
    )

    assert result == HostedHarnessGatewayOutput("job-long", "pending")
    assert acts.launches == 1
    poll_turns = [turn for turn in acts.turns if turn[0] == "poll"]
    cancel_turns = [turn for turn in acts.turns if turn[0] == "cancel"]
    assert acts.turns[:5] == poll_turns
    assert acts.turns[5:] == cancel_turns
    assert len(poll_turns) == 5
    # Full 30-minute cleanup retry window measured from the first cancel turn
    # rather than workflow start (measuring from start would stop at <= 116 turns
    # after 5 * 15s poll turns; allow 118..121 for test-server wall-clock drift).
    assert 118 <= len(cancel_turns) <= 121
    assert all(attempt == "attempt-1" for _, attempt, _ in acts.turns)
    assert len({run_id for _, _, run_id in cancel_turns}) > 1


@workflow.defn(name="HostedHarnessGatewayWorkflow")
class _LegacyDevGatewayWorkflow:
    """Pre-patch dev HostedHarnessGatewayWorkflow used to generate replay fixtures."""

    def __init__(self) -> None:
        self.cancel_requested = False

    @workflow.signal
    def cancel(self) -> None:
        self.cancel_requested = True

    @workflow.run
    async def run(self, input: HostedHarnessGatewayInput) -> HostedHarnessGatewayOutput:
        attempt_id = None
        while True:
            if attempt_id is None:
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
                attempt_id = launched.attempt_id
            attempt_input = HostedHarnessAttemptInput(attempt_id=attempt_id)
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
                if outcome.done:
                    return HostedHarnessGatewayOutput(
                        job_id=input.job_id, state=outcome.state
                    )
                await workflow.sleep(timedelta(seconds=15))


@pytest.mark.asyncio
async def test_legacy_dev_histories_replay_without_nondeterminism(
    temporal_test_server_options,
):
    launch_started = asyncio.Event()
    release_launch = asyncio.Event()

    class LegacyActivities:
        def __init__(self, *, cancel_settle_turn: int, block_launch: bool) -> None:
            self.cancel_settle_turn = cancel_settle_turn
            self.block_launch = block_launch
            self.cancel_calls = 0

        @activity.defn(name="launch_hosted_harness_job")
        async def launch(
            self, _: HostedHarnessGatewayInput
        ) -> HostedHarnessLaunchOutput:
            if self.block_launch:
                launch_started.set()
                await release_launch.wait()
            return HostedHarnessLaunchOutput(attempt_id="attempt-legacy")

        @activity.defn(name="poll_hosted_harness_attempt")
        async def poll(self, _: HostedHarnessAttemptInput) -> HostedHarnessPollOutput:
            return HostedHarnessPollOutput(done=False, state="pending")

        @activity.defn(name="cancel_hosted_harness_attempt")
        async def cancel(self, _: HostedHarnessAttemptInput) -> HostedHarnessPollOutput:
            self.cancel_calls += 1
            done = self.cancel_calls >= self.cancel_settle_turn
            return HostedHarnessPollOutput(
                done=done, state="canceled" if done else "cleaning_up"
            )

    replayer = Replayer(
        workflows=[HostedHarnessGatewayWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
    )

    # Case (a): Cancel signal arrived while launch was running on dev.
    acts_launch_cancel = LegacyActivities(cancel_settle_turn=2, block_launch=True)
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[_LegacyDevGatewayWorkflow],
            activities=[
                acts_launch_cancel.launch,
                acts_launch_cancel.poll,
                acts_launch_cancel.cancel,
            ],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                _LegacyDevGatewayWorkflow.run,
                HostedHarnessGatewayInput(
                    job_id="job-legacy-launch-cancel",
                    endpoint_base_url="https://example.test",
                    max_infrastructure_attempts=2,
                    initial_backoff_seconds=1,
                    max_backoff_seconds=4,
                ),
                id=f"legacy-launch-cancel-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            await asyncio.wait_for(launch_started.wait(), timeout=15)
            await handle.signal(_LegacyDevGatewayWorkflow.cancel)
            release_launch.set()
            result = await asyncio.wait_for(handle.result(), timeout=30)
            assert result.state == "canceled"
            history_a = await handle.fetch_history()

    await replayer.replay_workflow(history_a)

    # Case (b): Cancel cleanup ran past 30 minutes (125 turns) on dev.
    acts_long_cancel = LegacyActivities(cancel_settle_turn=125, block_launch=False)
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[_LegacyDevGatewayWorkflow],
            activities=[
                acts_long_cancel.launch,
                acts_long_cancel.poll,
                acts_long_cancel.cancel,
            ],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                _LegacyDevGatewayWorkflow.run,
                HostedHarnessGatewayInput(
                    job_id="job-legacy-long-cancel",
                    endpoint_base_url="https://example.test",
                    max_infrastructure_attempts=2,
                    initial_backoff_seconds=1,
                    max_backoff_seconds=4,
                ),
                id=f"legacy-long-cancel-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            await handle.signal(_LegacyDevGatewayWorkflow.cancel)
            result = await asyncio.wait_for(handle.result(), timeout=60)
            assert result.state == "canceled"
            history_b = await handle.fetch_history()

    await replayer.replay_workflow(history_b)


@pytest.mark.asyncio
async def test_legacy_dev_history_ignores_mixed_version_poll_cancel_requested(
    temporal_test_server_options,
):
    class MixedVersionActivities:
        def __init__(self) -> None:
            self.poll_calls = 0

        @activity.defn(name="launch_hosted_harness_job")
        async def launch(
            self, _: HostedHarnessGatewayInput
        ) -> HostedHarnessLaunchOutput:
            return HostedHarnessLaunchOutput(attempt_id="attempt-mixed")

        @activity.defn(name="poll_hosted_harness_attempt")
        async def poll(self, _: HostedHarnessAttemptInput) -> HostedHarnessPollOutput:
            self.poll_calls += 1
            if self.poll_calls == 1:
                return HostedHarnessPollOutput(
                    done=False, state="running", cancel_requested=True
                )
            return HostedHarnessPollOutput(done=True, state="completed")

    acts = MixedVersionActivities()
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[_LegacyDevGatewayWorkflow],
            activities=[acts.launch, acts.poll],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                _LegacyDevGatewayWorkflow.run,
                HostedHarnessGatewayInput(
                    job_id="job-legacy-mixed-poll-cancel",
                    endpoint_base_url="https://example.test",
                    max_infrastructure_attempts=2,
                    initial_backoff_seconds=1,
                    max_backoff_seconds=4,
                ),
                id=f"legacy-mixed-poll-cancel-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            result = await asyncio.wait_for(handle.result(), timeout=30)
            assert result.state == "completed"
            history = await handle.fetch_history()

    replayer = Replayer(
        workflows=[HostedHarnessGatewayWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
    )
    await replayer.replay_workflow(history)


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

            # Wait until the workflow has finished launch and started the 60s cert-wait timer,
            # so cancel wakes the sibling cert wait rather than racing launch completion.
            async def _wait_for_cert_timer() -> None:
                while True:
                    history = await handle.fetch_history()
                    if any(
                        event.event_type == EventType.EVENT_TYPE_TIMER_STARTED
                        and event.timer_started_event_attributes.start_to_fire_timeout.seconds
                        >= 60
                        for event in history.events
                    ):
                        return
                    await asyncio.sleep(0.05)

            await asyncio.wait_for(_wait_for_cert_timer(), timeout=15)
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
