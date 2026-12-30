"""MCP credential schedules for the agentcc gateway.

Credential expiry alerts and refreshes register their ``ScheduleConfig``
entries here.

- ``agentcc-mcp-shared-evictions-retry`` (every minute) retries the shared
  static credential evictions the gateway has not confirmed (W4), a bounded
  number per tick, so a revoked, lapsed or replaced shared secret's revision
  never waits for its org's next credential change to stop on every gateway
  replica (``agentcc.services.mcp_shared_credential_lifecycle.retry_pending``).
  With nothing pending a tick reads one query and calls nothing.
- ``agentcc-mcp-vendor-revocations-retry`` (every five minutes) asks the vendors
  to revoke the accounts of removed apps, and once a day those that gave no
  answer (``agentcc.services.mcp_connection_cleanup.retry_pending``).
"""

import structlog

from tfc.temporal.drop_in import temporal_activity
from tfc.temporal.schedules.config import ScheduleConfig

logger = structlog.get_logger(__name__)

# A run that overlaps the next tick is skipped (ScheduleOverlapPolicy.SKIP);
# the tick stops starting slots after its own budget, well inside this.
RETRY_TIME_LIMIT = 120
# Its last account may start at 60 s, and a vendor's few answers take 10 s each.
REVOCATION_TIME_LIMIT = 240


@temporal_activity(time_limit=RETRY_TIME_LIMIT, queue="default", max_retries=0)
def retry_agentcc_mcp_shared_evictions_activity():
    """One tick: the unconfirmed shared static evictions, bounded."""
    from agentcc.services.mcp_shared_credential_lifecycle import retry_pending

    result = retry_pending()
    logger.info("agentcc_mcp_shared_evictions_retried", **result)
    return result


@temporal_activity(time_limit=REVOCATION_TIME_LIMIT, queue="default", max_retries=0)
def retry_agentcc_mcp_vendor_revocations_activity():
    """One run: the accounts whose vendor has not confirmed yet, bounded."""
    from agentcc.services.mcp_connection_cleanup import retry_pending

    result = retry_pending()
    logger.info("agentcc_mcp_vendor_revocations_retried", **result)
    return result


AGENTCC_MCP_CREDENTIAL_SCHEDULES: list[ScheduleConfig] = [
    ScheduleConfig(
        schedule_id="agentcc-mcp-shared-evictions-retry",
        activity_name="retry_agentcc_mcp_shared_evictions_activity",
        interval_seconds=60,
        queue="default",
        description=(
            "Retry the shared MCP credential gateway evictions the gateway has "
            "not confirmed, a bounded number per tick (every minute)"
        ),
    ),
    ScheduleConfig(
        schedule_id="agentcc-mcp-vendor-revocations-retry",
        activity_name="retry_agentcc_mcp_vendor_revocations_activity",
        interval_seconds=300,
        queue="default",
        description=(
            "Ask the vendors to revoke the MCP accounts of removed apps, and once "
            "a day those not confirmed, a bounded number per run (every 5 minutes)"
        ),
    ),
]
