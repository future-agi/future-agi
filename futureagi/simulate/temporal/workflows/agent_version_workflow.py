from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, CancelledError

from simulate.temporal.constants import QUEUE_RUNNER, READING_ACTIVITY_TIMEOUT_SECONDS
from simulate.temporal.types.agent_version import (
    AgentVersionFailure,
    AgentVersionInput,
    AgentVersionOutput,
    AgentVersionStep,
)

_QUICK_RETRY = RetryPolicy(
    maximum_attempts=5,
    initial_interval=timedelta(seconds=5),
    maximum_interval=timedelta(minutes=1),
)
_SANDBOX_NOT_CONFIGURED = (
    "SandboxProviderConfigurationError",
    "SandboxProviderUnavailableError",
)
# A clone or a sandbox provider's outage can outlast a minute; a reading the
# service refused for good returns a failed step instead of raising.
_STEP_RETRY = RetryPolicy(
    maximum_attempts=3,
    initial_interval=timedelta(seconds=30),
    maximum_interval=timedelta(minutes=5),
    non_retryable_error_types=list(_SANDBOX_NOT_CONFIGURED),
)
_READ_TIMEOUT = timedelta(seconds=READING_ACTIVITY_TIMEOUT_SECONDS)
# Waiting turns one run keeps before it continues as new (the history stays small).
_MAX_WAIT_TURNS = 500


@workflow.defn
class AgentVersionWorkflow:
    """One new code version of an Agents-page agent: set aside the older ones still
    waiting, store its code, read it, then check and activate it. Each step can
    run again; a retry of the version starts the workflow over and the steps
    already done are skipped."""

    def __init__(self) -> None:
        self.cancel_requested = False

    @workflow.signal
    def cancel(self) -> None:
        self.cancel_requested = True

    def _is_cancel_requested(self) -> bool:
        # A method, so a type checker does not narrow the flag to False across the
        # awaits below: a signal can set it while the workflow is suspended.
        return self.cancel_requested

    @workflow.run
    async def run(self, input: AgentVersionInput) -> AgentVersionOutput:
        if not input.resume_at_read:
            try:
                await self._activity(
                    "supersede_agent_versions",
                    input,
                    start_to_close_timeout=timedelta(minutes=2),
                    retry_policy=_QUICK_RETRY,
                )
            except ActivityError as exc:
                return await self._gave_up(
                    input, "supersede_agent_versions", exc, "Starting this version"
                )
        capacity_wait_patched = workflow.patched("agent-reading-capacity-wait-v1")
        carry_wait_patched = capacity_wait_patched and workflow.patched(
            "agent-reading-capacity-wait-v2"
        )
        check_id = input.check_id or workflow.info().run_id
        first_wait_at = input.first_wait_at
        wait_turns = 0
        for name, timeout in (
            ("snapshot_agent_version", timedelta(minutes=15)),
            ("read_agent_version", _READ_TIMEOUT),
        ):
            if name == "snapshot_agent_version" and input.resume_at_read:
                continue
            while True:
                if self._is_cancel_requested():
                    return AgentVersionOutput(
                        version_id=input.version_id, status="cancelled"
                    )
                step_input = (
                    replace(input, supports_capacity_wait=True)
                    if capacity_wait_patched and name == "read_agent_version"
                    else input
                )
                if carry_wait_patched and name == "read_agent_version":
                    step_input = replace(
                        step_input, first_wait_at=first_wait_at, check_id=check_id
                    )
                try:
                    step: AgentVersionStep = await self._activity(
                        name,
                        step_input,
                        start_to_close_timeout=timeout,
                        heartbeat_timeout=timedelta(minutes=2),
                        retry_policy=_STEP_RETRY,
                        result_type=AgentVersionStep,
                    )
                except ActivityError as exc:
                    return await self._gave_up(input, name, exc, "Reading the agent")
                if step.status == "waiting_for_capacity" and capacity_wait_patched:
                    delay = max(1.0, float(step.retry_after_seconds or 10.0))
                    if carry_wait_patched:
                        if first_wait_at is None:
                            first_wait_at = workflow.now().isoformat()
                        wait_turns += 1
                    try:
                        await workflow.wait_condition(
                            lambda: self.cancel_requested,
                            timeout=timedelta(seconds=delay),
                        )
                    except TimeoutError:
                        pass
                    if carry_wait_patched:
                        # A cancel that arrives at the boundary ends the run here,
                        # not in the run that would start from it.
                        if self._is_cancel_requested():
                            return AgentVersionOutput(
                                version_id=input.version_id, status="cancelled"
                            )
                        if (
                            wait_turns >= _MAX_WAIT_TURNS
                            or workflow.info().is_continue_as_new_suggested()
                        ):
                            workflow.continue_as_new(
                                replace(
                                    input,
                                    first_wait_at=first_wait_at,
                                    resume_at_read=True,
                                    check_id=check_id,
                                )
                            )
                    continue
                if step.status == "failed":
                    await self._fail(
                        input, step.code, step.message, retryable=step.retryable
                    )
                    return AgentVersionOutput(
                        version_id=input.version_id, status="failed"
                    )
                if step.status == "skipped" and step.code == "not_pending":
                    return AgentVersionOutput(
                        version_id=input.version_id, status="not_pending"
                    )
                break
        if self._is_cancel_requested():
            return AgentVersionOutput(version_id=input.version_id, status="cancelled")
        try:
            status = await self._activity(
                "check_agent_version",
                input,
                start_to_close_timeout=timedelta(minutes=15),
                heartbeat_timeout=timedelta(minutes=2),
                retry_policy=_STEP_RETRY,
                result_type=str,
            )
        except ActivityError as exc:
            return await self._gave_up(
                input, "check_agent_version", exc, "Checking this version"
            )
        return AgentVersionOutput(version_id=input.version_id, status=str(status))

    async def _gave_up(
        self, input: AgentVersionInput, name: str, exc: ActivityError, doing: str
    ) -> AgentVersionOutput:
        if isinstance(exc.cause, CancelledError):
            raise exc
        workflow.logger.warning(
            "Agent version %s could not finish %s: %s", input.version_id, name, exc
        )
        cause = exc.cause
        if (
            isinstance(cause, ApplicationError)
            and cause.type == "HostedHarnessError"
            and len(cause.details) == 3
        ):
            code, message, retryable = cause.details
            await self._fail(input, str(code), str(message), retryable=bool(retryable))
        elif (
            isinstance(cause, ApplicationError)
            and cause.type in _SANDBOX_NOT_CONFIGURED
        ):
            workflow.logger.warning(
                "Agent version %s has no sandbox provider: %s",
                input.version_id,
                cause.message,
            )
            await self._fail(
                input,
                "sandbox_provider_not_configured",
                f"{doing} couldn't finish: this server's sandbox provider is not"
                " set up. Ask your admin to set it up.",
                retryable=False,
            )
        else:
            await self._fail(
                input,
                "agent_reading_unavailable",
                f"{doing} couldn't finish. Try again.",
                retryable=True,
            )
        return AgentVersionOutput(version_id=input.version_id, status="failed")

    async def _activity(self, name: str, input, **options):
        return await workflow.execute_activity(
            name, input, task_queue=QUEUE_RUNNER, **options
        )

    async def _fail(
        self, input: AgentVersionInput, code: str, message: str, *, retryable: bool
    ) -> None:
        await workflow.execute_activity(
            "fail_agent_version",
            AgentVersionFailure(
                version_id=input.version_id,
                code=code,
                message=message,
                retryable=retryable,
            ),
            task_queue=QUEUE_RUNNER,
            start_to_close_timeout=timedelta(minutes=1),
            schedule_to_close_timeout=timedelta(hours=1),
            retry_policy=RetryPolicy(maximum_interval=timedelta(minutes=1)),
        )
