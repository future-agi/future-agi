"""Activities of AgentFixWorkflow. Each runs one step of
simulate.services.agent_fix_sandbox, where the decisions live."""

from __future__ import annotations

from temporalio import activity

from simulate.temporal.activities.hosted_runner import _run_db
from simulate.temporal.types.agent_fix import (
    AgentFixCloseInput,
    AgentFixInput,
    AgentFixIssueCloseInput,
    AgentFixIssueInput,
    AgentFixIssueLook,
    AgentFixLaunch,
    AgentFixVariations,
    AgentFixWatch,
    AgentFixWatchInput,
)
from tfc.temporal.common.heartbeat import Heartbeater


@activity.defn(name="launch_agent_fix_sandbox")
async def launch_agent_fix_sandbox(input: AgentFixInput) -> AgentFixLaunch:
    from simulate.services.agent_fix_sandbox import launch

    async with Heartbeater():
        return await _run_db(launch, input.fix_run_id, segment=input.segment)


@activity.defn(name="advance_agent_fix_variations")
async def advance_agent_fix_variations(input: AgentFixInput) -> AgentFixVariations:
    """One look at the fix's first step, which also takes it as far as it can go now."""
    from simulate.services.agent_fix_variations import advance, step_minutes

    step = await _run_db(advance, input.fix_run_id, segment=input.segment)
    minutes = await _run_db(step_minutes, input.fix_run_id, step)
    return AgentFixVariations(step=step, minutes=minutes)


@activity.defn(name="advance_agent_fix_issue")
async def advance_agent_fix_issue(input: AgentFixIssueInput) -> AgentFixIssueLook:
    """One look at a Run Epoch from an issue whose baseline runs."""
    from simulate.services.agent_fix_issue import advance_issue_job

    return AgentFixIssueLook(done=await _run_db(advance_issue_job, input.job_id))


@activity.defn(name="close_agent_fix_issue")
async def close_agent_fix_issue(input: AgentFixIssueCloseInput) -> None:
    """Durably end an issue job when its workflow exhausts outage retries."""
    from simulate.services.agent_fix_issue import close_issue_job

    await _run_db(
        close_issue_job,
        input.job_id,
        code=input.code,
        message=input.message,
    )


@activity.defn(name="watch_agent_fix_engine")
async def watch_agent_fix_engine(input: AgentFixWatchInput) -> AgentFixWatch:
    """One look at the engine. The workflow waits between looks, so a fix holds no worker
    slot while its engine works."""
    from simulate.services.agent_fix_sandbox import observe

    observation = await _run_db(
        observe, input.fix_run_id, input.command_id, segment=input.segment
    )
    return AgentFixWatch(observation=observation)


@activity.defn(name="release_agent_fix_sandbox")
async def release_agent_fix_sandbox(input: AgentFixInput) -> None:
    from simulate.services.agent_fix_sandbox import release

    async with Heartbeater():
        await _run_db(
            release, input.fix_run_id, segment=input.segment, release_acquiring=True
        )


@activity.defn(name="close_agent_fix_run")
async def close_agent_fix_run(input: AgentFixCloseInput) -> None:
    from simulate.models import AgentFixRun
    from simulate.services.agent_fix_runs import close_fix_run

    failure = {"code": input.code, "message": input.message} if input.code else None
    await _run_db(
        close_fix_run,
        input.fix_run_id,
        AgentFixRun.State(input.state),
        failure=failure,
        expected_segment=input.segment,
    )
