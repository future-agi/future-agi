from __future__ import annotations

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, CancelledError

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

_LAUNCH_RETRY = RetryPolicy(
    # A sandbox provider's outage can outlast a minute.
    maximum_attempts=5,
    initial_interval=timedelta(seconds=5),
    maximum_interval=timedelta(minutes=2),
    # Configuration a retry cannot fix.
    non_retryable_error_types=[
        "HostedHarnessError",
        "SandboxProviderConfigurationError",
        "SandboxProviderUnavailableError",
    ],
)
_WATCH_RETRY = RetryPolicy(
    maximum_attempts=3,
    initial_interval=timedelta(seconds=5),
    maximum_interval=timedelta(seconds=30),
)
_WATCH_PAUSE = timedelta(seconds=15)
# Before an engine is started again: long enough for a model or platform blip to pass.
_RELAUNCH_PAUSE = timedelta(minutes=2)
# Before a fix held back by the running-fix caps asks again (legacy pre-signal patch).
_QUEUE_PAUSE = timedelta(minutes=1)
# Safety fallback timer while waiting for an admission signal.
_QUEUE_FALLBACK_PAUSE = timedelta(minutes=10)
# Fixes started before the first step existed replay without it.
_VARIATIONS_PATCH = "agent-fix-variations"
# Fixes started before admission signaling replay with the legacy 1-minute pause.
_ADMISSION_SIGNAL_PATCH = "agent-fix-admission-signal"
# Fixes started before launch-queue separation replay on QUEUE_RUNNER.
_LAUNCH_QUEUE_PATCH = "agent-fix-launch-queue-v1"
# Fixes waiting on shared sandbox capacity poll faster than the 10-minute signal fallback.
_SANDBOX_CAPACITY_PAUSE_PATCH = "agent-fix-sandbox-capacity-pause-v1"
# Fixes started before ended-signal wake replay with the legacy 120-second watch tick.
_ENDED_SIGNAL_PATCH = "agent-fix-ended-signal-v1"
_LEGACY_WATCH_TICK_SECONDS = 120


@workflow.defn
class AgentFixWorkflow:
    """Owns the sandbox of one "Fix my agent" run: starts the engine, watches it, starts it
    again after a pause when it dies, and always deletes the sandbox at the end. A run
    with too few failing cases first writes variations of them, on a clock of its own.
    simulate.services.agent_fix_sandbox and agent_fix_variations decide what each step
    saw."""

    def __init__(self) -> None:
        self.cancel_requested = False
        self.admitted = False
        self.ended_segments: set[int] = set()
        self._segment = 0

    @workflow.signal
    def cancel(self) -> None:
        self.cancel_requested = True

    @workflow.signal
    def admit(self) -> None:
        self.admitted = True

    @workflow.signal
    def ended(self, signal: AgentFixEndedSignal) -> None:
        self.ended_segments.add(signal.segment)

    @workflow.run
    async def run(self, input: AgentFixInput) -> AgentFixOutput:
        self._segment = input.segment
        try:
            observation = None
            if workflow.patched(_VARIATIONS_PATCH):
                observation = await self._variations(input)
            if observation is None:
                observation = await self._drive(input)
        finally:
            await self._release(input)
        if observation == Observation.STOPPING:
            await self._close(input, "stopped")
        return AgentFixOutput(fix_run_id=input.fix_run_id, observation=observation)

    async def _variations(self, input: AgentFixInput) -> Observation | None:
        """The fix's first step, when its run had too few failing cases; None once the fix
        goes on to its engine. The step's time is its own, and each look says how much of
        it the step may have used by then (step_minutes)."""
        began = None
        while not self.cancel_requested:
            try:
                result = await workflow.execute_activity(
                    "advance_agent_fix_variations",
                    input,
                    task_queue=QUEUE_RUNNER,
                    # A builder message, or a check run's creation, and the database.
                    start_to_close_timeout=timedelta(minutes=2),
                    retry_policy=_WATCH_RETRY,
                    result_type=AgentFixVariations,
                )
            except ActivityError as exc:
                if isinstance(exc.cause, CancelledError):
                    raise
                # An outage: the step's caps still end it once the database answers.
                workflow.logger.warning(
                    "Agent fix %s variations unavailable: %s", input.fix_run_id, exc
                )
                await workflow.sleep(_WATCH_PAUSE)
                continue
            step = result.step
            if step == VariationsStep.DONE:
                return None
            if step == VariationsStep.ENDED:
                return Observation.ENDED
            if step == VariationsStep.STOPPING:
                return Observation.STOPPING
            if step == VariationsStep.WAITING:
                await self._wait_for_slot()
                if (
                    workflow.patched(_ENDED_SIGNAL_PATCH)
                    and self._is_ended(input.segment)
                    and not self.cancel_requested
                ):
                    return Observation.ENDED
                continue
            began = began or workflow.now()
            cap = result.minutes
            if workflow.now() - began >= timedelta(minutes=cap):
                await self._close(
                    input,
                    "failed",
                    "fix_variations_timeout",
                    f"writing and checking variations of the failing cases took over"
                    f" {cap} minutes",
                )
                return Observation.ENDED
            if workflow.patched(_ENDED_SIGNAL_PATCH):
                await self._wait_watch(
                    timedelta(seconds=AGENT_FIX_VARIATIONS_TICK_SECONDS),
                    segment=input.segment,
                )
                if self._is_ended(input.segment) and not self.cancel_requested:
                    return Observation.ENDED
            else:
                await self._wait(timedelta(seconds=AGENT_FIX_VARIATIONS_TICK_SECONDS))
        return Observation.STOPPING

    async def _drive(self, input: AgentFixInput) -> Observation:
        """Keep an engine running until the run ends or the user stops it."""
        while not self.cancel_requested:
            try:
                launch_queue = (
                    (input.launch_task_queue or QUEUE_RUNNER)
                    if workflow.patched(_LAUNCH_QUEUE_PATCH)
                    else QUEUE_RUNNER
                )
                launch = await workflow.execute_activity(
                    "launch_agent_fix_sandbox",
                    input,
                    task_queue=launch_queue,
                    # Creating the sandbox alone can take five minutes.
                    start_to_close_timeout=timedelta(minutes=10),
                    heartbeat_timeout=timedelta(minutes=1),
                    retry_policy=_LAUNCH_RETRY,
                    result_type=AgentFixLaunch,
                )
            except ActivityError as exc:
                if isinstance(exc.cause, CancelledError):
                    raise
                if (
                    workflow.patched(_ENDED_SIGNAL_PATCH)
                    and self._is_ended(input.segment)
                    and not self.cancel_requested
                ):
                    return Observation.ENDED
                workflow.logger.error(
                    "Agent fix %s could not start its sandbox: %s",
                    input.fix_run_id,
                    exc,
                )
                await self._close(input, "failed", "fix_sandbox_failed", _cause(exc))
                return Observation.ENDED
            if launch.observation == Observation.WAITING:
                if launch.capacity_wait and workflow.patched(
                    _SANDBOX_CAPACITY_PAUSE_PATCH
                ):
                    if workflow.patched(_ENDED_SIGNAL_PATCH):
                        await self._wait_watch(_WATCH_PAUSE, segment=input.segment)
                    else:
                        await self._wait(_WATCH_PAUSE)
                else:
                    await self._wait_for_slot()
                if (
                    workflow.patched(_ENDED_SIGNAL_PATCH)
                    and self._is_ended(input.segment)
                    and not self.cancel_requested
                ):
                    return Observation.ENDED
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
            # The engine died, or stopped on a failure a later launch may not meet (a model or
            # platform outage). The next launch starts it again, or ends the run once its
            # sandboxes are used up; a stop during the pause ends it at once.
            if workflow.patched(_ENDED_SIGNAL_PATCH):
                await self._wait_watch(_RELAUNCH_PAUSE, segment=input.segment)
                if self._is_ended(input.segment) and not self.cancel_requested:
                    return Observation.ENDED
            else:
                await self._wait(_RELAUNCH_PAUSE)
        return Observation.STOPPING

    def _is_ended(self, segment: int) -> bool:
        return segment in self.ended_segments

    async def _wait(self, pause: timedelta) -> None:
        """Wait without holding a worker slot; a stop ends the wait at once."""
        try:
            await workflow.wait_condition(lambda: self.cancel_requested, timeout=pause)
        except TimeoutError:
            pass

    async def _wait_watch(self, pause: timedelta, *, segment: int) -> None:
        """Wait without holding a worker slot; stop or matching-segment end wakes at once."""
        try:
            await workflow.wait_condition(
                lambda: self.cancel_requested or self._is_ended(segment),
                timeout=pause,
            )
        except TimeoutError:
            pass

    async def _wait_for_slot(self) -> None:
        """Wait until promoted by ``admit`` signal, cancelled, ended, or fallback expires."""
        if workflow.patched(_ADMISSION_SIGNAL_PATCH):
            use_ended_signal = workflow.patched(_ENDED_SIGNAL_PATCH)
            if self.admitted:
                self.admitted = False
                return
            if use_ended_signal and self._is_ended(self._segment):
                return
            try:
                await workflow.wait_condition(
                    lambda: (
                        self.cancel_requested
                        or self.admitted
                        or (use_ended_signal and self._is_ended(self._segment))
                    ),
                    timeout=_QUEUE_FALLBACK_PAUSE,
                )
            except TimeoutError:
                pass
            self.admitted = False
        else:
            await self._wait(_QUEUE_PAUSE)

    async def _watch(self, input: AgentFixWatchInput) -> Observation:
        """Watch the engine until something changes."""
        use_ended_signal = workflow.patched(_ENDED_SIGNAL_PATCH)
        while not self.cancel_requested:
            if use_ended_signal and self._is_ended(input.segment):
                return Observation.ENDED
            try:
                watch = await workflow.execute_activity(
                    "watch_agent_fix_engine",
                    input,
                    task_queue=QUEUE_RUNNER,
                    # Up to five sandbox API calls on E2B: the command log's read
                    # of 60 seconds at most and up to four others of 15 each (120 s
                    # in all), plus diagnostics and the database.
                    start_to_close_timeout=timedelta(minutes=3),
                    retry_policy=_WATCH_RETRY,
                    result_type=AgentFixWatch,
                )
            except ActivityError as exc:
                if isinstance(exc.cause, CancelledError):
                    raise
                # Only an outage reaches here (the sandbox API, the network, the database,
                # or a lost worker): the service ends the run itself on any other error.
                # An outage must not end a live engine. Each look reads the run's deadline
                # and the engine's last report before the sandbox, so a dead engine or a
                # late run still ends once the database answers.
                workflow.logger.warning(
                    "Agent fix %s watch unavailable: %s", input.fix_run_id, exc
                )
                if use_ended_signal:
                    await self._wait_watch(_WATCH_PAUSE, segment=input.segment)
                else:
                    await workflow.sleep(_WATCH_PAUSE)
                continue
            if watch.observation != Observation.RUNNING:
                return watch.observation
            if use_ended_signal:
                await self._wait_watch(
                    timedelta(seconds=AGENT_FIX_WATCH_TICK_SECONDS),
                    segment=input.segment,
                )
            else:
                await self._wait(timedelta(seconds=_LEGACY_WATCH_TICK_SECONDS))
        return Observation.STOPPING

    async def _release(self, input: AgentFixInput) -> None:
        try:
            await workflow.execute_activity(
                "release_agent_fix_sandbox",
                input,
                task_queue=QUEUE_RUNNER,
                # A provider delete waits up to two minutes.
                start_to_close_timeout=timedelta(minutes=5),
                heartbeat_timeout=timedelta(minutes=1),
                retry_policy=RetryPolicy(
                    maximum_attempts=5,
                    initial_interval=timedelta(seconds=5),
                    maximum_interval=timedelta(minutes=1),
                ),
            )
        except ActivityError as exc:
            # Fail open: the sandbox's lease, renewed only while it is watched, deletes it.
            workflow.logger.error(
                "Agent fix %s could not delete its sandbox: %s", input.fix_run_id, exc
            )

    async def _close(
        self, input: AgentFixInput, state: str, code: str = "", message: str = ""
    ) -> None:
        await workflow.execute_activity(
            "close_agent_fix_run",
            AgentFixCloseInput(
                fix_run_id=input.fix_run_id,
                state=state,
                code=code,
                message=message,
                segment=input.segment,
            ),
            task_queue=QUEUE_RUNNER,
            start_to_close_timeout=timedelta(minutes=1),
            # Closing is idempotent; keep trying through a database outage.
            schedule_to_close_timeout=timedelta(hours=1),
            retry_policy=RetryPolicy(maximum_interval=timedelta(minutes=1)),
        )


def _cause(exc: ActivityError) -> str:
    cause = exc.cause
    return str(getattr(cause, "message", "") or cause or exc)[:500]
