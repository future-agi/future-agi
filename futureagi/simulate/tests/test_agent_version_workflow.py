import uuid
from datetime import timedelta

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
