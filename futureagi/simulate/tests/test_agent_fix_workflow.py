"""AgentFixWorkflow against fake activities: what it does with each thing the service saw.
The service's own decisions (deadline, attempt limit, stale reports) are tested in
test_agent_fix_sandbox.py."""

import asyncio
import uuid
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, CancelledError
from temporalio.service import RPCError, RPCStatusCode
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

from simulate.temporal.client import _signal_agent_fix_ended_async
from simulate.temporal.constants import (
    AGENT_FIX_VARIATIONS_TICK_SECONDS,
    AGENT_FIX_WATCH_TICK_SECONDS,
    QUEUE_RUNNER,
)
from simulate.temporal.types.agent_fix import (
    AgentFixCloseInput,
    AgentFixEndedSignal,
    AgentFixInput,
    AgentFixLaunch,
    AgentFixOutput,
    AgentFixVariations,
    AgentFixWatch,
    AgentFixWatchInput,
    Observation,
    VariationsStep,
)
from simulate.temporal.workflows.agent_fix_workflow import AgentFixWorkflow


class FakeActivities:
    """Each launch returns the next of ``launches``; each watch the next of ``watches``;
    each look at the first step the next of ``variations``, then DONE. The step may take
    the builder's 60 minutes while it writes and ``check_minutes`` once it checks."""

    def __init__(self, launches, watches=(), variations=(), check_minutes=90):
        self.launches = list(launches)
        self.watches = list(watches)
        self.variations = list(variations)
        self.check_minutes = check_minutes
        self.variation_looks = 0
        self.launch_calls = 0
        self.watched: list[str] = []
        self.released = 0
        self.closed: list[AgentFixCloseInput] = []
        self.segments: list[tuple[str, int]] = []

    @activity.defn(name="advance_agent_fix_variations")
    async def advance(self, _input: AgentFixInput) -> AgentFixVariations:
        self.segments.append(("advance", _input.segment))
        self.variation_looks += 1
        step = self.variations.pop(0) if self.variations else VariationsStep.DONE
        await asyncio.sleep(0.01)
        minutes = {
            VariationsStep.WRITING: 60,
            VariationsStep.CHECKING: self.check_minutes,
        }.get(step, 0)
        return AgentFixVariations(step=step, minutes=minutes)

    @activity.defn(name="launch_agent_fix_sandbox")
    async def launch(self, _input: AgentFixInput) -> AgentFixLaunch:
        self.segments.append(("launch", _input.segment))
        self.launch_calls += 1
        outcome = self.launches.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    @activity.defn(name="watch_agent_fix_engine")
    async def watch(self, input: AgentFixWatchInput) -> AgentFixWatch:
        self.segments.append(("watch", input.segment))
        self.watched.append(input.command_id)
        outcome = self.watches.pop(0) if self.watches else Observation.RUNNING
        if isinstance(outcome, Exception):
            raise outcome
        # Lets a test's signal land.
        await asyncio.sleep(0.01)
        return AgentFixWatch(observation=outcome)

    @activity.defn(name="release_agent_fix_sandbox")
    async def release(self, _input: AgentFixInput) -> None:
        self.segments.append(("release", _input.segment))
        self.released += 1

    @activity.defn(name="close_agent_fix_run")
    async def close(self, input: AgentFixCloseInput) -> None:
        self.segments.append(("close", input.segment))
        self.closed.append(input)

    def all(self):
        return [self.advance, self.launch, self.watch, self.release, self.close]


def _started(command_id="engine-1"):
    return AgentFixLaunch(observation=Observation.RUNNING, command_id=command_id)


async def _run(
    activities,
    temporal_test_server_options,
    *,
    signal_after_watch=False,
    signal_after_launch=False,
):
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[AgentFixWorkflow],
            activities=activities.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                AgentFixWorkflow.run,
                AgentFixInput(fix_run_id="fix-1"),
                id=f"agent-fix-test-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            if signal_after_watch:
                while not activities.watched:
                    await asyncio.sleep(0.01)
                await handle.signal(AgentFixWorkflow.cancel)
            if signal_after_launch:
                while not activities.launch_calls:
                    await asyncio.sleep(0.01)
                await handle.signal(AgentFixWorkflow.cancel)
            return await handle.result()


@pytest.mark.asyncio
async def test_engine_finishing_the_run_ends_the_workflow_and_deletes_the_sandbox(
    temporal_test_server_options,
):
    activities = FakeActivities(
        launches=[_started()],
        watches=[Observation.RUNNING, Observation.ENDED],
    )

    result = await _run(activities, temporal_test_server_options)

    assert result.observation == Observation.ENDED
    assert activities.launch_calls == 1
    assert activities.watched == ["engine-1", "engine-1"]
    assert activities.released == 1
    # The engine's report closed the run; the workflow adds nothing.
    assert activities.closed == []


@pytest.mark.asyncio
async def test_cancel_signal_deletes_the_sandbox_and_closes_the_run_as_stopped(
    temporal_test_server_options,
):
    activities = FakeActivities(launches=[_started()])

    result = await _run(
        activities, temporal_test_server_options, signal_after_watch=True
    )

    assert result.observation == Observation.STOPPING
    assert activities.launch_calls == 1
    assert activities.released == 1
    assert activities.closed == [
        AgentFixCloseInput(fix_run_id="fix-1", state="stopped")
    ]


@pytest.mark.asyncio
async def test_a_stopping_run_seen_by_the_watch_is_closed_as_stopped(
    temporal_test_server_options,
):
    # request_stop writes "stopping" before it signals; the watch alone is enough.
    activities = FakeActivities(launches=[_started()], watches=[Observation.STOPPING])

    result = await _run(activities, temporal_test_server_options)

    assert result.observation == Observation.STOPPING
    assert activities.released == 1
    assert [close.state for close in activities.closed] == ["stopped"]


@pytest.mark.asyncio
async def test_engine_death_relaunches_once_then_the_launch_ends_the_run(
    temporal_test_server_options,
):
    # The second launch is the last sandbox; the third finds them used up and closes the
    # run as fix_engine_died (the service's decision), so it reports ENDED.
    activities = FakeActivities(
        launches=[
            _started("engine-1"),
            _started("engine-2"),
            AgentFixLaunch(observation=Observation.ENDED),
        ],
        watches=[Observation.ENGINE_GONE, Observation.ENGINE_GONE],
    )

    result = await _run(activities, temporal_test_server_options)

    assert result.observation == Observation.ENDED
    assert activities.launch_calls == 3
    assert activities.watched == ["engine-1", "engine-2"]
    assert activities.released == 1
    assert activities.closed == []


@pytest.mark.asyncio
async def test_a_sandbox_that_cannot_start_fails_the_run_instead_of_leaving_it_running(
    temporal_test_server_options,
):
    activities = FakeActivities(
        launches=[
            ApplicationError(
                "E2B template not found", type="HostedHarnessError", non_retryable=True
            )
        ]
    )

    result = await _run(activities, temporal_test_server_options)

    assert result.observation == Observation.ENDED
    assert activities.launch_calls == 1
    assert activities.closed == [
        AgentFixCloseInput(
            fix_run_id="fix-1",
            state="failed",
            code="fix_sandbox_failed",
            message="E2B template not found",
        )
    ]
    assert activities.released == 1


@pytest.mark.asyncio
async def test_a_failing_watch_is_retried_instead_of_ending_a_live_engine(
    temporal_test_server_options,
):
    # Three failures exhaust the first watch activity's retries; the workflow watches again.
    unavailable = ApplicationError("sandbox API timed out")
    activities = FakeActivities(
        launches=[_started()],
        watches=[unavailable, unavailable, unavailable, Observation.ENDED],
    )

    result = await _run(activities, temporal_test_server_options)

    assert result.observation == Observation.ENDED
    assert activities.launch_calls == 1
    assert len(activities.watched) == 4
    assert activities.closed == []
    assert activities.released == 1


@pytest.mark.asyncio
async def test_the_workflow_looks_again_after_each_wait(temporal_test_server_options):
    activities = FakeActivities(
        launches=[_started()],
        watches=[Observation.RUNNING, Observation.RUNNING, Observation.ENDED],
    )

    result = await _run(activities, temporal_test_server_options)

    assert result.observation == Observation.ENDED
    assert len(activities.watched) == 3


@pytest.mark.asyncio
async def test_a_fix_held_back_by_the_caps_asks_again_then_starts(
    temporal_test_server_options,
):
    activities = FakeActivities(
        launches=[
            AgentFixLaunch(observation=Observation.WAITING),
            AgentFixLaunch(observation=Observation.WAITING),
            _started(),
        ],
        watches=[Observation.ENDED],
    )

    result = await _run(activities, temporal_test_server_options)

    assert result.observation == Observation.ENDED
    assert activities.launch_calls == 3
    assert activities.watched == ["engine-1"]
    assert activities.closed == []


@pytest.mark.asyncio
async def test_a_stop_ends_the_wait_for_room_at_once(temporal_test_server_options):
    activities = FakeActivities(
        launches=[AgentFixLaunch(observation=Observation.WAITING)],
    )

    result = await _run(
        activities, temporal_test_server_options, signal_after_launch=True
    )

    assert result.observation == Observation.STOPPING
    assert activities.launch_calls == 1
    assert activities.watched == []
    assert [closed.state for closed in activities.closed] == ["stopped"]


@pytest.mark.asyncio
async def test_a_run_stopped_before_its_first_sandbox_is_closed_as_stopped(
    temporal_test_server_options,
):
    activities = FakeActivities(
        launches=[AgentFixLaunch(observation=Observation.STOPPING)]
    )

    result = await _run(activities, temporal_test_server_options)

    assert result.observation == Observation.STOPPING
    assert activities.watched == []
    assert [close.state for close in activities.closed] == ["stopped"]
    assert activities.released == 1


@pytest.mark.asyncio
async def test_the_first_step_runs_before_the_engine_starts(
    temporal_test_server_options,
):
    activities = FakeActivities(
        launches=[_started()],
        watches=[Observation.ENDED],
        variations=[
            VariationsStep.WAITING,
            VariationsStep.WRITING,
            VariationsStep.CHECKING,
            VariationsStep.DONE,
        ],
    )

    result = await _run(activities, temporal_test_server_options)

    assert result.observation == Observation.ENDED
    assert activities.variation_looks == 4
    assert activities.launch_calls == 1
    assert activities.closed == []


@pytest.mark.asyncio
async def test_a_first_step_that_ends_the_fix_starts_no_engine(
    temporal_test_server_options,
):
    activities = FakeActivities(launches=[], variations=[VariationsStep.ENDED])

    result = await _run(activities, temporal_test_server_options)

    assert result.observation == Observation.ENDED
    assert activities.launch_calls == 0
    assert activities.released == 1
    assert activities.closed == []


@pytest.mark.asyncio
async def test_a_builder_past_its_cap_ends_the_fix_on_the_step_s_own_clock(
    temporal_test_server_options,
):
    # Each look waits a minute; the builder has 60 of them.
    activities = FakeActivities(launches=[], variations=[VariationsStep.WRITING] * 70)

    result = await _run(activities, temporal_test_server_options)

    assert result.observation == Observation.ENDED
    assert activities.launch_calls == 0
    assert [(one.state, one.code) for one in activities.closed] == [
        ("failed", "fix_variations_timeout")
    ]
    assert 60 <= activities.variation_looks <= 62


@pytest.mark.asyncio
@pytest.mark.parametrize(("check_minutes", "timed_out"), [(20, True), (200, False)])
async def test_the_check_ends_on_the_time_its_run_allows_not_a_fixed_cap(
    temporal_test_server_options, check_minutes, timed_out
):
    # 120 looks a minute apart: past a 20-minute run's time, within a 200-minute one's.
    activities = FakeActivities(
        launches=[_started()],
        watches=[Observation.ENDED],
        variations=[VariationsStep.CHECKING] * 120,
        check_minutes=check_minutes,
    )

    result = await _run(activities, temporal_test_server_options)

    closed = [(one.state, one.code) for one in activities.closed]
    if timed_out:
        assert closed == [("failed", "fix_variations_timeout")]
        assert activities.launch_calls == 0
        assert 20 <= activities.variation_looks <= 22
    else:
        assert closed == []
        assert activities.launch_calls == 1
        assert result.observation == Observation.ENDED


@workflow.defn(name="AgentFixWorkflow")
class _BeforeVariations(AgentFixWorkflow):
    """The workflow as fixes started before their first step existed ran it."""

    @workflow.run
    async def run(self, input: AgentFixInput) -> AgentFixOutput:
        try:
            observation = await self._drive(input)
        finally:
            await self._release(input)
        return AgentFixOutput(fix_run_id=input.fix_run_id, observation=observation)


@workflow.defn(name="AgentFixWorkflow")
class _Unguarded(AgentFixWorkflow):
    """The first step without its patch guard."""

    @workflow.run
    async def run(self, input: AgentFixInput) -> AgentFixOutput:
        observation = await self._variations(input) or await self._drive(input)
        await self._release(input)
        return AgentFixOutput(fix_run_id=input.fix_run_id, observation=observation)


@pytest.mark.asyncio
async def test_a_fix_started_before_its_first_step_existed_replays_unchanged(
    temporal_test_server_options,
):
    activities = FakeActivities(launches=[_started()], watches=[Observation.ENDED])
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[_BeforeVariations],
            activities=activities.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                _BeforeVariations.run,
                AgentFixInput(fix_run_id="fix-1"),
                id=f"agent-fix-test-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            await handle.result()
        history = await handle.fetch_history()

    def replay(workflow_class):
        return Replayer(
            workflows=[workflow_class], workflow_runner=UnsandboxedWorkflowRunner()
        ).replay_workflow(history, raise_on_replay_failure=False)

    assert (await replay(AgentFixWorkflow)).replay_failure is None
    # Without the guard, the same history would not replay.
    assert (await replay(_Unguarded)).replay_failure is not None


@pytest.mark.asyncio
async def test_workflow_propagates_segment_to_every_activity(
    temporal_test_server_options,
):
    activities = FakeActivities(
        launches=[_started()],
        watches=[Observation.RUNNING],
    )
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[AgentFixWorkflow],
            activities=activities.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                AgentFixWorkflow.run,
                AgentFixInput(fix_run_id="fix-seg", segment=2),
                id=f"agent-fix-test-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            while not activities.watched:
                await asyncio.sleep(0.01)
            await handle.signal(AgentFixWorkflow.cancel)
            result = await handle.result()

    assert result.observation == Observation.STOPPING
    assert activities.segments == [
        ("advance", 2),
        ("launch", 2),
        ("watch", 2),
        ("release", 2),
        ("close", 2),
    ]
    assert activities.closed == [
        AgentFixCloseInput(fix_run_id="fix-seg", state="stopped", segment=2)
    ]


@pytest.mark.asyncio
async def test_admit_signal_wakes_waiting_drive_workflow_without_fallback_wait(
    temporal_test_server_options,
):
    activities = FakeActivities(
        launches=[AgentFixLaunch(observation=Observation.WAITING), _started()],
        watches=[Observation.ENDED],
    )
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[AgentFixWorkflow],
            activities=activities.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                AgentFixWorkflow.run,
                AgentFixInput(fix_run_id="fix-1"),
                id=f"agent-fix-test-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            while activities.launch_calls < 1:
                await asyncio.sleep(0.01)
            await handle.signal(AgentFixWorkflow.admit)
            result = await handle.result()

    assert result.observation == Observation.ENDED
    assert activities.launch_calls == 2
    assert activities.watched == ["engine-1"]


@pytest.mark.asyncio
async def test_admit_signal_wakes_waiting_variations_workflow(
    temporal_test_server_options,
):
    activities = FakeActivities(
        launches=[_started()],
        watches=[Observation.ENDED],
        variations=[VariationsStep.WAITING, VariationsStep.DONE],
    )
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[AgentFixWorkflow],
            activities=activities.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                AgentFixWorkflow.run,
                AgentFixInput(fix_run_id="fix-1"),
                id=f"agent-fix-test-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            while activities.variation_looks < 1:
                await asyncio.sleep(0.01)
            await handle.signal(AgentFixWorkflow.admit)
            result = await handle.result()

    assert result.observation == Observation.ENDED
    assert activities.variation_looks == 2
    assert activities.launch_calls == 1


@pytest.mark.asyncio
async def test_admit_signal_arriving_before_wait_consumes_flag_immediately(
    temporal_test_server_options,
):
    class SlowWaitLaunchActivities(FakeActivities):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.in_launch = asyncio.Event()
            self.release_launch = asyncio.Event()

        @activity.defn(name="launch_agent_fix_sandbox")
        async def launch(self, _input: AgentFixInput) -> AgentFixLaunch:
            if self.launch_calls == 0:
                self.in_launch.set()
                await self.release_launch.wait()
            return await super().launch(_input)

    activities = SlowWaitLaunchActivities(
        launches=[AgentFixLaunch(observation=Observation.WAITING), _started()],
        watches=[Observation.ENDED],
    )
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[AgentFixWorkflow],
            activities=activities.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                AgentFixWorkflow.run,
                AgentFixInput(fix_run_id="fix-1"),
                id=f"agent-fix-test-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            await activities.in_launch.wait()
            await handle.signal(AgentFixWorkflow.admit)
            activities.release_launch.set()
            result = await handle.result()

    assert result.observation == Observation.ENDED
    assert activities.launch_calls == 2


@workflow.defn(name="AgentFixWorkflow")
class _BeforeAdmissionSignal(AgentFixWorkflow):
    @workflow.run
    async def run(self, input: AgentFixInput) -> AgentFixOutput:
        return await super().run(input)

    async def _wait_for_slot(self) -> None:
        await self._wait(timedelta(minutes=1))


@pytest.mark.asyncio
async def test_pre_admission_signal_waiting_history_replays_cleanly(
    temporal_test_server_options,
):
    activities = FakeActivities(
        launches=[AgentFixLaunch(observation=Observation.WAITING), _started()],
        watches=[Observation.ENDED],
    )
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[_BeforeAdmissionSignal],
            activities=activities.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                _BeforeAdmissionSignal.run,
                AgentFixInput(fix_run_id="fix-1"),
                id=f"agent-fix-test-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            await handle.result()
        history = await handle.fetch_history()

    result = await Replayer(
        workflows=[AgentFixWorkflow], workflow_runner=UnsandboxedWorkflowRunner()
    ).replay_workflow(history, raise_on_replay_failure=False)
    assert result.replay_failure is None


@pytest.mark.asyncio
async def test_agent_fix_capacity_wait_uses_short_pause_not_ten_minute_fallback(
    temporal_test_server_options,
):
    from temporalio.api.enums.v1 import EventType

    activities = FakeActivities(
        launches=[
            AgentFixLaunch(observation=Observation.WAITING, capacity_wait=True),
            _started(),
        ],
        watches=[Observation.ENDED],
    )
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[AgentFixWorkflow],
            activities=activities.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                AgentFixWorkflow.run,
                AgentFixInput(fix_run_id="fix-cap-wait"),
                id=f"agent-fix-cap-wait-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            result = await asyncio.wait_for(handle.result(), timeout=30)
            history = await handle.fetch_history()

    assert result.observation == Observation.ENDED
    assert activities.launch_calls == 2
    timers = [
        event.timer_started_event_attributes.start_to_fire_timeout.seconds
        for event in history.events
        if event.event_type == EventType.EVENT_TYPE_TIMER_STARTED
    ]
    assert timers == [15]


@pytest.mark.asyncio
async def test_ended_signal_wakes_watch_immediately_without_extra_watch_activity(
    temporal_test_server_options,
):
    first_watch_done = asyncio.Event()

    class SignalingWatchActivities(FakeActivities):
        @activity.defn(name="watch_agent_fix_engine")
        async def watch(self, input: AgentFixWatchInput) -> AgentFixWatch:
            result = await super().watch(input)
            first_watch_done.set()
            return result

    activities = SignalingWatchActivities(
        launches=[_started()],
        watches=[Observation.RUNNING, Observation.RUNNING],
    )
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[AgentFixWorkflow],
            activities=activities.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            with env.auto_time_skipping_disabled():
                started_at = await env.get_current_time()
                handle = await env.client.start_workflow(
                    AgentFixWorkflow.run,
                    AgentFixInput(fix_run_id="fix-1"),
                    id=f"agent-fix-test-{uuid.uuid4()}",
                    task_queue=QUEUE_RUNNER,
                )
                await first_watch_done.wait()
                await handle.signal(
                    AgentFixWorkflow.ended,
                    AgentFixEndedSignal(segment=0, state="ready"),
                )
                result = await asyncio.wait_for(handle.result(), timeout=15.0)
                finished_at = await env.get_current_time()

    assert result.observation == Observation.ENDED
    # Woke from the watch wait and exited without executing a second watch RPC.
    assert activities.watched == ["engine-1"]
    assert activities.released == 1
    assert activities.closed == []
    assert (finished_at - started_at) < timedelta(seconds=AGENT_FIX_WATCH_TICK_SECONDS)


@pytest.mark.asyncio
async def test_ended_signal_ignores_stale_segment_and_wakes_on_current_segment(
    temporal_test_server_options,
):
    watch_count = 0
    first_watch_seen = asyncio.Event()
    second_watch_seen = asyncio.Event()

    class SegmentedActivities(FakeActivities):
        @activity.defn(name="watch_agent_fix_engine")
        async def watch(self, input: AgentFixWatchInput) -> AgentFixWatch:
            nonlocal watch_count
            result = await super().watch(input)
            watch_count += 1
            if watch_count == 1:
                first_watch_seen.set()
            elif watch_count == 2:
                second_watch_seen.set()
            return result

    activities = SegmentedActivities(
        launches=[_started()],
        watches=[Observation.RUNNING, Observation.RUNNING, Observation.RUNNING],
    )
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[AgentFixWorkflow],
            activities=activities.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                AgentFixWorkflow.run,
                AgentFixInput(fix_run_id="fix-1", segment=2),
                id=f"agent-fix-test-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            await first_watch_seen.wait()
            # Late signals from earlier segments must not close segment 2.
            await handle.signal(
                AgentFixWorkflow.ended,
                AgentFixEndedSignal(segment=0, state="out_of_budget"),
            )
            await handle.signal(
                AgentFixWorkflow.ended,
                AgentFixEndedSignal(segment=1, state="out_of_time"),
            )
            # Advance time-skipping clock past the 240s watch tick; stale signals must not close segment 2.
            await env.sleep(timedelta(seconds=AGENT_FIX_WATCH_TICK_SECONDS + 1))
            await second_watch_seen.wait()
            await handle.signal(
                AgentFixWorkflow.ended,
                AgentFixEndedSignal(segment=2, state="ready"),
            )
            result = await handle.result()

    assert result.observation == Observation.ENDED
    assert len(activities.watched) == 2
    assert activities.released == 1
    assert all(seg == 2 for _step, seg in activities.segments)


@pytest.mark.asyncio
async def test_ended_signal_wakes_wait_for_slot_without_relaunching(
    temporal_test_server_options,
):
    waiting_seen = asyncio.Event()

    class WaitingLaunchActivities(FakeActivities):
        @activity.defn(name="launch_agent_fix_sandbox")
        async def launch(self, input: AgentFixInput) -> AgentFixLaunch:
            result = await super().launch(input)
            waiting_seen.set()
            return result

    activities = WaitingLaunchActivities(
        launches=[
            AgentFixLaunch(observation=Observation.WAITING),
            AgentFixLaunch(observation=Observation.WAITING),
        ],
    )
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[AgentFixWorkflow],
            activities=activities.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            with env.auto_time_skipping_disabled():
                handle = await env.client.start_workflow(
                    AgentFixWorkflow.run,
                    AgentFixInput(fix_run_id="fix-1"),
                    id=f"agent-fix-test-{uuid.uuid4()}",
                    task_queue=QUEUE_RUNNER,
                )
                await waiting_seen.wait()
                await handle.signal(
                    AgentFixWorkflow.ended,
                    AgentFixEndedSignal(segment=0, state="stopped"),
                )
                result = await asyncio.wait_for(handle.result(), timeout=15.0)

    assert result.observation == Observation.ENDED
    # Exits directly after _wait_for_slot without re-invoking launch_agent_fix_sandbox.
    assert activities.launch_calls == 1
    assert activities.released == 1


@workflow.defn(name="AgentFixWorkflow")
class _BeforeEndedSignal:
    """Exact pre-PR AgentFixWorkflow (120s watch tick, no ended-signal patch)."""

    def __init__(self) -> None:
        self.cancel_requested = False
        self.admitted = False

    @workflow.signal
    def cancel(self) -> None:
        self.cancel_requested = True

    @workflow.signal
    def admit(self) -> None:
        self.admitted = True

    @workflow.run
    async def run(self, input: AgentFixInput) -> AgentFixOutput:
        try:
            observation = None
            if workflow.patched("agent-fix-variations"):
                observation = await self._variations(input)
            if observation is None:
                observation = await self._drive(input)
        finally:
            await self._release(input)
        if observation == Observation.STOPPING:
            await self._close(input, "stopped")
        return AgentFixOutput(fix_run_id=input.fix_run_id, observation=observation)

    async def _variations(self, input: AgentFixInput) -> Observation | None:
        began = None
        while not self.cancel_requested:
            result = await workflow.execute_activity(
                "advance_agent_fix_variations",
                input,
                task_queue=QUEUE_RUNNER,
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=RetryPolicy(
                    maximum_attempts=3,
                    initial_interval=timedelta(seconds=5),
                    maximum_interval=timedelta(seconds=30),
                ),
                result_type=AgentFixVariations,
            )
            step = result.step
            if step == VariationsStep.DONE:
                return None
            if step == VariationsStep.ENDED:
                return Observation.ENDED
            if step == VariationsStep.STOPPING:
                return Observation.STOPPING
            if step == VariationsStep.WAITING:
                await self._wait_for_slot()
                continue
            began = began or workflow.now()
            await self._wait(timedelta(seconds=AGENT_FIX_VARIATIONS_TICK_SECONDS))
        return Observation.STOPPING

    async def _drive(self, input: AgentFixInput) -> Observation:
        while not self.cancel_requested:
            launch = await workflow.execute_activity(
                "launch_agent_fix_sandbox",
                input,
                task_queue=QUEUE_RUNNER,
                start_to_close_timeout=timedelta(minutes=10),
                heartbeat_timeout=timedelta(minutes=1),
                result_type=AgentFixLaunch,
            )
            if launch.observation == Observation.WAITING:
                await self._wait_for_slot()
                continue
            if launch.observation != Observation.RUNNING:
                return launch.observation
            observation = await self._watch(
                AgentFixWatchInput(
                    fix_run_id=input.fix_run_id,
                    command_id=launch.command_id,
                    segment=input.segment,
                )
            )
            if observation != Observation.ENGINE_GONE:
                return observation
            await self._wait(timedelta(minutes=2))
        return Observation.STOPPING

    async def _wait(self, pause: timedelta) -> None:
        try:
            await workflow.wait_condition(lambda: self.cancel_requested, timeout=pause)
        except TimeoutError:
            pass

    async def _wait_for_slot(self) -> None:
        if workflow.patched("agent-fix-admission-signal"):
            if self.admitted:
                self.admitted = False
                return
            try:
                await workflow.wait_condition(
                    lambda: self.cancel_requested or self.admitted,
                    timeout=timedelta(minutes=10),
                )
            except TimeoutError:
                pass
            self.admitted = False
        else:
            await self._wait(timedelta(minutes=1))

    async def _watch(self, input: AgentFixWatchInput) -> Observation:
        while not self.cancel_requested:
            try:
                watch = await workflow.execute_activity(
                    "watch_agent_fix_engine",
                    input,
                    task_queue=QUEUE_RUNNER,
                    start_to_close_timeout=timedelta(minutes=2),
                    retry_policy=RetryPolicy(
                        maximum_attempts=3,
                        initial_interval=timedelta(seconds=5),
                        maximum_interval=timedelta(seconds=30),
                    ),
                    result_type=AgentFixWatch,
                )
            except ActivityError as exc:
                if isinstance(exc.cause, CancelledError):
                    raise
                await workflow.sleep(timedelta(seconds=15))
                continue
            if watch.observation != Observation.RUNNING:
                return watch.observation
            await self._wait(timedelta(seconds=120))
        return Observation.STOPPING

    async def _release(self, input: AgentFixInput) -> None:
        await workflow.execute_activity(
            "release_agent_fix_sandbox",
            input,
            task_queue=QUEUE_RUNNER,
            start_to_close_timeout=timedelta(minutes=5),
            heartbeat_timeout=timedelta(minutes=1),
        )

    async def _close(self, input: AgentFixInput, state: str) -> None:
        await workflow.execute_activity(
            "close_agent_fix_run",
            AgentFixCloseInput(
                fix_run_id=input.fix_run_id,
                state=state,
                segment=input.segment,
            ),
            task_queue=QUEUE_RUNNER,
            start_to_close_timeout=timedelta(minutes=1),
        )


@pytest.mark.asyncio
async def test_pre_ended_signal_histories_replay_cleanly_across_all_wait_points(
    temporal_test_server_options,
):
    """Pre-PR histories covering variations tick, slot wait, watch tick, watch outage sleep,
    and ENGINE_GONE relaunch pause must replay cleanly on the new AgentFixWorkflow."""

    class OutageOnceActivities(FakeActivities):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._failed_once = False

        @activity.defn(name="watch_agent_fix_engine")
        async def watch(self, input: AgentFixWatchInput) -> AgentFixWatch:
            if not self._failed_once:
                self._failed_once = True
                raise ApplicationError("temporary outage", non_retryable=True)
            return await super().watch(input)

    scenarios = [
        FakeActivities(
            variations=[VariationsStep.WRITING, VariationsStep.DONE],
            launches=[
                AgentFixLaunch(observation=Observation.WAITING),
                _started("e1"),
                _started("e2"),
            ],
            watches=[Observation.RUNNING, Observation.ENGINE_GONE, Observation.ENDED],
        ),
        OutageOnceActivities(
            launches=[_started("e1")],
            watches=[Observation.RUNNING, Observation.ENDED],
        ),
    ]

    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        for activities in scenarios:
            async with Worker(
                env.client,
                task_queue=QUEUE_RUNNER,
                workflows=[_BeforeEndedSignal],
                activities=activities.all(),
                workflow_runner=UnsandboxedWorkflowRunner(),
            ):
                handle = await env.client.start_workflow(
                    _BeforeEndedSignal.run,
                    AgentFixInput(fix_run_id="fix-1"),
                    id=f"agent-fix-test-{uuid.uuid4()}",
                    task_queue=QUEUE_RUNNER,
                )
                await handle.result()
            history = await handle.fetch_history()
            result = await Replayer(
                workflows=[AgentFixWorkflow],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ).replay_workflow(history, raise_on_replay_failure=False)
            assert result.replay_failure is None


@pytest.mark.asyncio
async def test_pre_ended_signal_history_replays_and_continues_live_on_new_worker(
    temporal_test_server_options,
):
    """A pre-PR workflow paused in _watch replays on the new worker with the patch pinned
    False and finishes live on the legacy 120s path without NondeterminismError."""
    first_watch_done = asyncio.Event()

    class PauseAfterFirstWatchActivities(FakeActivities):
        @activity.defn(name="watch_agent_fix_engine")
        async def watch(self, input: AgentFixWatchInput) -> AgentFixWatch:
            result = await super().watch(input)
            first_watch_done.set()
            return result

    activities = PauseAfterFirstWatchActivities(
        launches=[_started("engine-1")],
        watches=[Observation.RUNNING, Observation.ENDED],
    )
    workflow_id = f"agent-fix-live-handoff-{uuid.uuid4()}"
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        # Phase 1: pre-PR worker runs launch + first watch and enters the legacy 120s timer.
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[_BeforeEndedSignal],
            activities=activities.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
            max_cached_workflows=0,
        ):
            with env.auto_time_skipping_disabled():
                handle = await env.client.start_workflow(
                    _BeforeEndedSignal.run,
                    AgentFixInput(fix_run_id="fix-1"),
                    id=workflow_id,
                    task_queue=QUEUE_RUNNER,
                )
                await first_watch_done.wait()
                for _ in range(50):
                    history = await handle.fetch_history()
                    if any(
                        e.HasField("timer_started_event_attributes")
                        for e in history.events
                    ):
                        break
                    await asyncio.sleep(0.05)
                else:
                    raise AssertionError("pre-PR worker never started the 120s timer")

        # Phase 2: new worker picks up the live workflow, replays with patch pinned False,
        # ignores ended on the legacy path, and finishes live on the next watch tick.
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[AgentFixWorkflow],
            activities=activities.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
            max_cached_workflows=0,
        ):
            await handle.signal(
                AgentFixWorkflow.ended,
                AgentFixEndedSignal(segment=0, state="ready"),
            )
            result = await asyncio.wait_for(handle.result(), timeout=15.0)

    assert result.observation == Observation.ENDED
    assert activities.watched == ["engine-1", "engine-1"]
    assert activities.released == 1


@pytest.mark.asyncio
async def test_fallback_240s_watch_still_catches_silent_engine_death(
    temporal_test_server_options,
):
    assert AGENT_FIX_WATCH_TICK_SECONDS == 240
    activities = FakeActivities(
        launches=[_started("engine-1"), _started("engine-2")],
        watches=[Observation.RUNNING, Observation.ENGINE_GONE, Observation.ENDED],
    )
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[AgentFixWorkflow],
            activities=activities.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            started_at = await env.get_current_time()
            handle = await env.client.start_workflow(
                AgentFixWorkflow.run,
                AgentFixInput(fix_run_id="fix-1"),
                id=f"agent-fix-test-{uuid.uuid4()}",
                task_queue=QUEUE_RUNNER,
            )
            result = await handle.result()
            finished_at = await env.get_current_time()

    assert result.observation == Observation.ENDED
    assert activities.launch_calls == 2
    assert activities.watched == ["engine-1", "engine-1", "engine-2"]
    assert activities.released == 1
    # 240s fallback watch tick + 120s relaunch pause.
    assert (finished_at - started_at) >= timedelta(seconds=360)


@pytest.mark.asyncio
async def test_ended_signal_wakes_relaunch_pause_without_second_launch(
    temporal_test_server_options,
):
    watch_done = asyncio.Event()

    class GoneWatchActivities(FakeActivities):
        @activity.defn(name="watch_agent_fix_engine")
        async def watch(self, input: AgentFixWatchInput) -> AgentFixWatch:
            result = await super().watch(input)
            watch_done.set()
            return result

    activities = GoneWatchActivities(
        launches=[_started("engine-1"), _started("engine-2")],
        watches=[Observation.ENGINE_GONE],
    )
    async with await WorkflowEnvironment.start_time_skipping(
        **temporal_test_server_options
    ) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE_RUNNER,
            workflows=[AgentFixWorkflow],
            activities=activities.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            with env.auto_time_skipping_disabled():
                handle = await env.client.start_workflow(
                    AgentFixWorkflow.run,
                    AgentFixInput(fix_run_id="fix-1"),
                    id=f"agent-fix-test-{uuid.uuid4()}",
                    task_queue=QUEUE_RUNNER,
                )
                await watch_done.wait()
                await handle.signal(
                    AgentFixWorkflow.ended,
                    AgentFixEndedSignal(segment=0, state="out_of_time"),
                )
                result = await asyncio.wait_for(handle.result(), timeout=15.0)

    assert result.observation == Observation.ENDED
    assert activities.launch_calls == 1
    assert activities.released == 1


@pytest.mark.asyncio
async def test_signal_agent_fix_ended_async_routes_by_segment_and_handles_rpc_errors():
    handle = MagicMock()
    handle.signal = AsyncMock()
    client = MagicMock()
    client.get_workflow_handle.return_value = handle

    with patch(
        "tfc.temporal.common.client.get_client",
        AsyncMock(return_value=client),
    ):
        await _signal_agent_fix_ended_async("run-abc", segment=0, state="ready")
        client.get_workflow_handle.assert_called_with("agent-fix-run-abc")
        handle.signal.assert_awaited_with(
            "ended", AgentFixEndedSignal(segment=0, state="ready")
        )

        await _signal_agent_fix_ended_async("run-abc", segment=3, state="out_of_budget")
        client.get_workflow_handle.assert_called_with("agent-fix-run-abc-s3")
        handle.signal.assert_awaited_with(
            "ended", AgentFixEndedSignal(segment=3, state="out_of_budget")
        )

        # Missing or already-closed workflows return silently.
        handle.signal = AsyncMock(
            side_effect=RPCError("missing", RPCStatusCode.NOT_FOUND, b"")
        )
        await _signal_agent_fix_ended_async("run-abc", segment=3, state="ready")

        handle.signal = AsyncMock(
            side_effect=RPCError("closed", RPCStatusCode.FAILED_PRECONDITION, b"")
        )
        await _signal_agent_fix_ended_async("run-abc", segment=3, state="ready")

        # Unexpected Temporal RPC failures propagate to the caller (fail-open warning log).
        handle.signal = AsyncMock(
            side_effect=RPCError("down", RPCStatusCode.UNAVAILABLE, b"")
        )
        with pytest.raises(RPCError):
            await _signal_agent_fix_ended_async("run-abc", segment=3, state="ready")
