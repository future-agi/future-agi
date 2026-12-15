"""Activities of AgentFixVerifyWorkflow."""

from __future__ import annotations

from temporalio import activity

from simulate.temporal.activities.hosted_runner import _run_db
from simulate.temporal.types.agent_fix import AgentFixVerifyInput, AgentFixVerifyLook


@activity.defn(name="prepare_agent_fix_recheck")
async def prepare_agent_fix_recheck(input: AgentFixVerifyInput) -> AgentFixVerifyLook:
    """Validate and apply an earlier winner's patch onto the current agent version
    outside the HTTP request thread, creating a candidate version or ending on conflict."""
    from simulate.services.agent_fix_verify import prepare_recheck_candidate

    return AgentFixVerifyLook(
        done=await _run_db(prepare_recheck_candidate, input.fix_run_id)
    )


@activity.defn(name="advance_agent_fix_verify")
async def advance_agent_fix_verify(input: AgentFixVerifyInput) -> AgentFixVerifyLook:
    """One look at a sandbox-free verify-change or stale re-check run."""
    from simulate.services.agent_fix_verify import advance_verify_change

    return AgentFixVerifyLook(
        done=await _run_db(advance_verify_change, input.fix_run_id)
    )
