import uuid
from datetime import datetime, timedelta

import pytest
from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

from simulate.temporal.constants import QUEUE_RUNNER, READING_ACTIVITY_TIMEOUT_SECONDS
from simulate.temporal.types.agent_version import (
    AgentVersionFailure,
    AgentVersionInput,
    AgentVersionOutput,
    AgentVersionStep,
)
from simulate.temporal.workflows.agent_version_workflow import AgentVersionWorkflow


class FakeActivities:
    def __init__(self, *, broken=()):
        self.broken = set(broken)
        self.ran = []
        self.failures = []

    def _step(self, name):
        self.ran.append(name)
        if name in self.broken:
            raise ApplicationError(f"{name} gave up", non_retryable=True)

    @activity.defn(name="supersede_agent_versions")
    async def supersede(self, _input: AgentVersionInput) -> None:
        self._step("supersede_agent_versions")

    @activity.defn(name="snapshot_agent_version")
    async def snapshot(self, _input: AgentVersionInput) -> AgentVersionStep:
        self._step("snapshot_agent_version")
        return AgentVersionStep(status="done")

    @activity.defn(name="read_agent_version")
    async def read(self, _input: AgentVersionInput) -> AgentVersionStep:
        self._step("read_agent_version")
        return AgentVersionStep(status="done")

    @activity.defn(name="check_agent_version")
    async def check(self, _input: AgentVersionInput) -> str:
        self._step("check_agent_version")
        return "passed"

    @activity.defn(name="fail_agent_version")
    async def fail(self, input: AgentVersionFailure) -> None:
        self.failures.append(input)

    def all(self):
        return [self.supersede, self.snapshot, self.read, self.check, self.fail]


async def _run(activities, temporal_test_server_options):
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[AgentVersionWorkflow],
            activities=activities.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            return await env.client.execute_workflow(
                AgentVersionWorkflow.run,
                AgentVersionInput(version_id="version-1"),
                id=f"agent-version-test-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )


@pytest.mark.asyncio
async def test_a_version_that_passes_every_step_is_not_failed(
    temporal_test_server_options,
):
    activities = FakeActivities()

    result = await _run(activities, temporal_test_server_options)

    assert result.status == "passed"
    assert activities.failures == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("broken", "doing"),
    [
        ("supersede_agent_versions", "Starting this version"),
        ("snapshot_agent_version", "Reading the agent"),
        ("read_agent_version", "Reading the agent"),
        ("check_agent_version", "Checking this version"),
    ],
)
async def test_a_step_out_of_retries_fails_the_version_instead_of_leaving_it_pending(
    temporal_test_server_options, broken, doing
):
    activities = FakeActivities(broken=[broken])

    result = await _run(activities, temporal_test_server_options)

    assert result.status == "failed"
    assert activities.ran[-1] == broken
    assert activities.failures == [
        AgentVersionFailure(
            version_id="version-1",
            code="agent_reading_unavailable",
            message=f"{doing} couldn't finish. Try again.",
            retryable=True,
        )
    ]


class CapacityWaitingReadActivities(FakeActivities):
    def __init__(self, *, wait_turns: int = 2) -> None:
        super().__init__()
        self.wait_turns = wait_turns
        self.read_calls = 0
        self.saw_supports_capacity_wait: list[bool] = []

    @activity.defn(name="read_agent_version")
    async def read(self, input: AgentVersionInput) -> AgentVersionStep:
        self.read_calls += 1
        self.saw_supports_capacity_wait.append(bool(input.supports_capacity_wait))
        if self.read_calls <= self.wait_turns:
            return AgentVersionStep(
                status="waiting_for_capacity", retry_after_seconds=2.0
            )
        return AgentVersionStep(status="done")


@pytest.mark.asyncio
async def test_read_agent_version_waits_for_capacity_and_replays(
    temporal_test_server_options,
):
    activities = CapacityWaitingReadActivities(wait_turns=2)
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[AgentVersionWorkflow],
            activities=activities.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                AgentVersionWorkflow.run,
                AgentVersionInput(version_id="version-wait"),
                id=f"agent-version-wait-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            result = await handle.result()
            history = await handle.fetch_history()

    assert result.status == "passed"
    assert activities.read_calls == 3
    assert activities.saw_supports_capacity_wait == [True, True, True]
    await Replayer(
        workflows=[AgentVersionWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ).replay_workflow(history)


@workflow.defn(name="AgentVersionWorkflow")
class _LegacyPrePatchAgentVersionWorkflow:
    @workflow.run
    async def run(self, input: AgentVersionInput) -> AgentVersionOutput:
        quick = RetryPolicy(
            maximum_attempts=5,
            initial_interval=timedelta(seconds=5),
            maximum_interval=timedelta(minutes=1),
        )
        step = RetryPolicy(
            maximum_attempts=3,
            initial_interval=timedelta(seconds=30),
            maximum_interval=timedelta(minutes=5),
            non_retryable_error_types=[
                "SandboxProviderConfigurationError",
                "SandboxProviderUnavailableError",
            ],
        )
        await workflow.execute_activity(
            "supersede_agent_versions",
            input,
            task_queue=QUEUE_RUNNER,
            start_to_close_timeout=timedelta(minutes=2),
            retry_policy=quick,
        )
        for name, timeout in (
            ("snapshot_agent_version", timedelta(minutes=15)),
            (
                "read_agent_version",
                timedelta(seconds=READING_ACTIVITY_TIMEOUT_SECONDS),
            ),
        ):
            await workflow.execute_activity(
                name,
                input,
                task_queue=QUEUE_RUNNER,
                start_to_close_timeout=timeout,
                heartbeat_timeout=timedelta(minutes=2),
                retry_policy=step,
                result_type=AgentVersionStep,
            )
        status = await workflow.execute_activity(
            "check_agent_version",
            input,
            task_queue=QUEUE_RUNNER,
            start_to_close_timeout=timedelta(minutes=15),
            heartbeat_timeout=timedelta(minutes=2),
            retry_policy=step,
            result_type=str,
        )
        return AgentVersionOutput(version_id=input.version_id, status=str(status))


@pytest.mark.asyncio
async def test_replayer_accepts_pre_patch_agent_version_history(
    temporal_test_server_options,
):
    activities = FakeActivities()
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[_LegacyPrePatchAgentVersionWorkflow],
            activities=activities.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                _LegacyPrePatchAgentVersionWorkflow.run,
                AgentVersionInput(version_id="version-pre-patch"),
                id=f"agent-version-pre-patch-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            result = await handle.result()
            pre_patch_history = await handle.fetch_history()

    assert result.status == "passed"
    await Replayer(
        workflows=[AgentVersionWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ).replay_workflow(pre_patch_history)


class RecordingReadActivities(FakeActivities):
    """A reading that waits for capacity `wait_turns` times, keeping what it was asked."""

    def __init__(self, *, wait_turns: int, cancel_on_turn: int | None = None) -> None:
        super().__init__()
        self.wait_turns = wait_turns
        self.cancel_on_turn = cancel_on_turn
        self.handle = None
        self.inputs: list[AgentVersionInput] = []

    @activity.defn(name="read_agent_version")
    async def read(self, input: AgentVersionInput) -> AgentVersionStep:
        self._step("read_agent_version")
        self.inputs.append(input)
        turn = len(self.inputs)
        if self.cancel_on_turn == turn:
            await self.handle.signal(AgentVersionWorkflow.cancel)
        if turn <= self.wait_turns:
            return AgentVersionStep(
                status="waiting_for_capacity", retry_after_seconds=2.0
            )
        return AgentVersionStep(status="done")


async def _run_recording(activities, temporal_test_server_options, *, follow_runs=True):
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[AgentVersionWorkflow],
            activities=activities.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                AgentVersionWorkflow.run,
                AgentVersionInput(version_id="version-carry"),
                id=f"agent-version-carry-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            activities.handle = handle
            result = await handle.result(follow_runs=follow_runs)
            history = await handle.fetch_history()
    return result, history


@pytest.mark.asyncio
async def test_every_turn_after_the_first_wait_carries_when_the_wait_began(
    temporal_test_server_options,
):
    activities = RecordingReadActivities(wait_turns=3)

    result, _ = await _run_recording(activities, temporal_test_server_options)

    assert result.status == "passed"
    first_wait = [i.first_wait_at for i in activities.inputs]
    assert first_wait[0] is None
    assert isinstance(first_wait[1], str)
    assert first_wait[1:] == [first_wait[1]] * 3
    assert datetime.fromisoformat(first_wait[1]).tzinfo is not None


@pytest.mark.asyncio
async def test_a_long_wait_continues_as_new_without_redoing_the_steps(
    temporal_test_server_options, monkeypatch
):
    from simulate.temporal.workflows import agent_version_workflow

    monkeypatch.setattr(agent_version_workflow, "_MAX_WAIT_TURNS", 2)
    activities = RecordingReadActivities(wait_turns=5)

    result, _ = await _run_recording(activities, temporal_test_server_options)

    assert result.status == "passed"
    assert len(activities.inputs) == 6
    assert activities.ran.count("supersede_agent_versions") == 1
    assert activities.ran.count("snapshot_agent_version") == 1
    assert activities.ran.count("check_agent_version") == 1
    # One check names the whole reading, before and after the continuation, and
    # the time the wait began is not reset.
    checks = {i.check_id for i in activities.inputs}
    assert len(checks) == 1 and None not in checks
    assert len({i.first_wait_at for i in activities.inputs[1:]}) == 1
    assert [i.resume_at_read for i in activities.inputs] == [
        False,
        False,
        True,
        True,
        True,
        True,
    ]


@pytest.mark.asyncio
async def test_a_cancel_at_the_continue_as_new_boundary_ends_the_run_cancelled(
    temporal_test_server_options, monkeypatch
):
    from simulate.temporal.workflows import agent_version_workflow

    monkeypatch.setattr(agent_version_workflow, "_MAX_WAIT_TURNS", 2)
    activities = RecordingReadActivities(wait_turns=9, cancel_on_turn=2)

    result, _ = await _run_recording(
        activities, temporal_test_server_options, follow_runs=False
    )

    assert result.status == "cancelled"
    assert len(activities.inputs) == 2
    assert "check_agent_version" not in activities.ran


@workflow.defn(name="AgentVersionWorkflow")
class _LegacyV1CapacityWaitAgentVersionWorkflow:
    """The workflow as it was after agent-reading-capacity-wait-v1 and before v2:
    it waits for capacity across turns but carries nothing between them."""

    def __init__(self) -> None:
        self.cancel_requested = False

    @workflow.signal
    def cancel(self) -> None:
        self.cancel_requested = True

    @workflow.run
    async def run(self, input: AgentVersionInput) -> AgentVersionOutput:
        await workflow.execute_activity(
            "supersede_agent_versions",
            input,
            task_queue=QUEUE_RUNNER,
            start_to_close_timeout=timedelta(minutes=2),
            retry_policy=RetryPolicy(
                maximum_attempts=5,
                initial_interval=timedelta(seconds=5),
                maximum_interval=timedelta(minutes=1),
            ),
        )
        capacity_wait_patched = workflow.patched("agent-reading-capacity-wait-v1")
        step_retry = RetryPolicy(
            maximum_attempts=3,
            initial_interval=timedelta(seconds=30),
            maximum_interval=timedelta(minutes=5),
            non_retryable_error_types=[
                "SandboxProviderConfigurationError",
                "SandboxProviderUnavailableError",
            ],
        )
        for name, timeout in (
            ("snapshot_agent_version", timedelta(minutes=15)),
            (
                "read_agent_version",
                timedelta(seconds=READING_ACTIVITY_TIMEOUT_SECONDS),
            ),
        ):
            while True:
                step_input = (
                    AgentVersionInput(
                        version_id=input.version_id, supports_capacity_wait=True
                    )
                    if capacity_wait_patched and name == "read_agent_version"
                    else input
                )
                step = await workflow.execute_activity(
                    name,
                    step_input,
                    task_queue=QUEUE_RUNNER,
                    start_to_close_timeout=timeout,
                    heartbeat_timeout=timedelta(minutes=2),
                    retry_policy=step_retry,
                    result_type=AgentVersionStep,
                )
                if step.status == "waiting_for_capacity" and capacity_wait_patched:
                    try:
                        await workflow.wait_condition(
                            lambda: self.cancel_requested,
                            timeout=timedelta(
                                seconds=max(1.0, float(step.retry_after_seconds))
                            ),
                        )
                    except TimeoutError:
                        pass
                    continue
                break
        status = await workflow.execute_activity(
            "check_agent_version",
            input,
            task_queue=QUEUE_RUNNER,
            start_to_close_timeout=timedelta(minutes=15),
            heartbeat_timeout=timedelta(minutes=2),
            retry_policy=step_retry,
            result_type=str,
        )
        return AgentVersionOutput(version_id=input.version_id, status=str(status))


@pytest.mark.asyncio
async def test_a_history_recorded_mid_wait_before_the_carry_replays(
    temporal_test_server_options,
):
    activities = CapacityWaitingReadActivities(wait_turns=2)
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[_LegacyV1CapacityWaitAgentVersionWorkflow],
            activities=activities.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                _LegacyV1CapacityWaitAgentVersionWorkflow.run,
                AgentVersionInput(version_id="version-v1"),
                id=f"agent-version-v1-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            result = await handle.result()
            v1_history = await handle.fetch_history()

    assert result.status == "passed"
    assert activities.read_calls == 3
    await Replayer(
        workflows=[AgentVersionWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ).replay_workflow(v1_history)


@pytest.mark.asyncio
async def test_the_continue_as_new_cap_does_not_reach_a_history_recorded_without_it(
    temporal_test_server_options, monkeypatch
):
    from simulate.temporal.workflows import agent_version_workflow

    activities = CapacityWaitingReadActivities(wait_turns=3)
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[_LegacyV1CapacityWaitAgentVersionWorkflow],
            activities=activities.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                _LegacyV1CapacityWaitAgentVersionWorkflow.run,
                AgentVersionInput(version_id="version-v1-long"),
                id=f"agent-version-v1-long-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            await handle.result()
            v1_history = await handle.fetch_history()

    # With a cap this low the new code would continue as new at turn 2, where the
    # recorded history goes on to a third read: it must not, for this history.
    monkeypatch.setattr(agent_version_workflow, "_MAX_WAIT_TURNS", 2)
    await Replayer(
        workflows=[AgentVersionWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ).replay_workflow(v1_history)
