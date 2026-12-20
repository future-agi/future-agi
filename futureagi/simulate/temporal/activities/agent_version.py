"""Activities of AgentVersionWorkflow. Each runs one step of
simulate.services.agent_version_steps, where the decisions live."""

from __future__ import annotations

from asgiref.sync import sync_to_async
from django.db import close_old_connections
from temporalio import activity
from temporalio.exceptions import ApplicationError

from simulate.temporal.types.agent_version import (
    AgentVersionFailure,
    AgentVersionInput,
    AgentVersionStep,
)
from tfc.temporal.common.heartbeat import Heartbeater


async def _run_db(fn, *args, **kwargs):
    """Run a step on a thread of its own: a reading holds its call for up to half
    an hour, and the shared thread would hold every other activity behind it."""

    from simulate.services.hosted_harness import HostedHarnessError

    def _call():
        close_old_connections()
        try:
            return fn(*args, **kwargs)
        finally:
            close_old_connections()

    try:
        return await sync_to_async(_call, thread_sensitive=False)()
    except HostedHarnessError as exc:
        raise ApplicationError(
            exc.message,
            exc.code,
            exc.message,
            exc.retryable,
            type="HostedHarnessError",
            non_retryable=not exc.retryable,
        ) from exc


def _step(outcome) -> AgentVersionStep:
    return AgentVersionStep(
        status=outcome.status,
        code=outcome.code,
        message=outcome.message,
        retryable=outcome.retryable,
    )


@activity.defn(name="supersede_agent_versions")
async def supersede_agent_versions(input: AgentVersionInput) -> list[str]:
    from simulate.services.agent_version_steps import supersede

    superseded: list[str] = await _run_db(supersede, input.version_id)
    for version_id in superseded:
        from simulate.temporal.client import cancel_agent_version_workflow

        await _run_db(cancel_agent_version_workflow, version_id)
    return superseded


def _parse_first_wait_at(value: str | None):
    """The workflow's ISO string as an aware UTC time; None when absent or unreadable."""
    from datetime import UTC, datetime

    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return (
        parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    )


@activity.defn(name="snapshot_agent_version")
async def snapshot_agent_version(input: AgentVersionInput) -> AgentVersionStep:
    from simulate.services.agent_version_steps import snapshot

    async with Heartbeater():
        return _step(await _run_db(snapshot, input.version_id))


@activity.defn(name="read_agent_version")
async def read_agent_version(input: AgentVersionInput) -> AgentVersionStep:
    from simulate.services.agent_version_steps import read
    from simulate.services.sandbox_admission import SandboxCapacityDeferred

    # The workflow run names the check: the same on every retry of this step, new
    # when Try again starts the workflow over. A run that continued as new carries
    # the first run's name, so one reading is one check. Read here, before the
    # step's thread.
    check_id = input.check_id or activity.info().workflow_run_id
    first_wait_at = _parse_first_wait_at(input.first_wait_at)

    def _run_read():
        from simulate.services.agent_reading_sandbox import capacity_wait_mode

        with capacity_wait_mode(
            yield_on_capacity=input.supports_capacity_wait,
            caller_enqueued_at=first_wait_at,
        ):
            return read(input.version_id, check_id=check_id)

    async with Heartbeater():
        try:
            return _step(await _run_db(_run_read))
        except SandboxCapacityDeferred as deferred:
            return AgentVersionStep(
                status="waiting_for_capacity",
                retry_after_seconds=deferred.retry_after_seconds,
            )


@activity.defn(name="check_agent_version")
async def check_agent_version(input: AgentVersionInput) -> str:
    from simulate.services.agent_version_steps import check

    async with Heartbeater():
        outcome: str = await _run_db(check, input.version_id)
        return outcome


@activity.defn(name="fail_agent_version")
async def fail_agent_version(input: AgentVersionFailure) -> None:
    from simulate.services.agent_version_steps import fail

    await _run_db(
        fail,
        input.version_id,
        code=input.code,
        message=input.message,
        retryable=input.retryable,
    )
