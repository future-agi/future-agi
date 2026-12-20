"""MCP tool-call approval audit reconciliation schedule.

``agentcc-mcp-approvals-reconcile`` (every minute) projects gateway MCP
approvals into ``AgentccMCPApproval`` so approvals used or expired without a
console visit still enter the Django audit log within gateway retention.
"""

import structlog

from tfc.temporal.drop_in import temporal_activity
from tfc.temporal.schedules.config import ScheduleConfig

logger = structlog.get_logger(__name__)

# A run that overlaps the next tick is skipped (ScheduleOverlapPolicy.SKIP).
RECONCILE_TIME_LIMIT = 120


@temporal_activity(time_limit=RECONCILE_TIME_LIMIT, queue="default", max_retries=0)
def reconcile_agentcc_mcp_approvals_activity():
    """Reconcile gateway MCP approvals for active and open-audit organizations."""
    from agentcc.approval_tasks import reconcile_mcp_approvals

    result = reconcile_mcp_approvals()
    logger.info("agentcc_mcp_approvals_reconciled", **result)
    return result


AGENTCC_MCP_APPROVAL_SCHEDULES: list[ScheduleConfig] = [
    ScheduleConfig(
        schedule_id="agentcc-mcp-approvals-reconcile",
        activity_name="reconcile_agentcc_mcp_approvals_activity",
        interval_seconds=60,
        queue="default",
        description=(
            "Reconcile gateway MCP approvals into the Django audit log (every minute)"
        ),
    ),
]
