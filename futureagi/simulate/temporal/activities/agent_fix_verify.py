"""Activities of AgentFixVerifyWorkflow."""

from __future__ import annotations

from temporalio import activity

from simulate.temporal.activities.hosted_runner import _run_db
from simulate.temporal.types.agent_fix import AgentFixVerifyInput, AgentFixVerifyLook


@activity.defn(name="advance_agent_fix_verify")
async def advance_agent_fix_verify(input: AgentFixVerifyInput) -> AgentFixVerifyLook:
    """One look at a sandbox-free verify-change run."""
    from simulate.services.agent_fix_verify import advance_verify_change

    return AgentFixVerifyLook(
        done=await _run_db(advance_verify_change, input.fix_run_id)
    )
