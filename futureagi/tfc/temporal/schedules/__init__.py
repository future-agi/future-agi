"""
Temporal schedules configuration.

This module defines scheduled workflows that run on a recurring basis,
replacing Celery Beat schedules.

Pattern:
- Async functions prefixed with `a_` for direct async usage
- Sync wrappers using `@async_to_sync` from asgiref
- Helper functions: create, update, delete, pause, unpause, trigger, exists
"""

# Config (no temporalio)
import importlib.util

from tfc.temporal.schedules.agentcc_alerts import AGENTCC_ALERT_SCHEDULES
from tfc.temporal.schedules.agentcc_key_notices import (
    AGENTCC_KEY_NOTICE_SCHEDULES,
)
from tfc.temporal.schedules.agentcc_key_rotation import (
    AGENTCC_KEY_ROTATION_SCHEDULES,
)
from tfc.temporal.schedules.agentcc_managed import AGENTCC_MANAGED_SCHEDULES
from tfc.temporal.schedules.agentcc_mcp_approvals import (
    AGENTCC_MCP_APPROVAL_SCHEDULES,
)
from tfc.temporal.schedules.agentcc_mcp_credentials import (
    AGENTCC_MCP_CREDENTIAL_SCHEDULES,
)
from tfc.temporal.schedules.agentcc_mcp_revisions import (
    AGENTCC_MCP_REVISION_SCHEDULES,
)
from tfc.temporal.schedules.agentcc_retention import AGENTCC_RETENTION_SCHEDULES
from tfc.temporal.schedules.agentcc_webhooks import AGENTCC_WEBHOOK_SCHEDULES
from tfc.temporal.schedules.attachment_lifecycle import (
    ATTACHMENT_LIFECYCLE_SCHEDULES,
)
from tfc.temporal.schedules.attachments import ATTACHMENT_SCHEDULES
from tfc.temporal.schedules.billing import BILLING_SCHEDULES, get_ee_cloud_schedules
from tfc.temporal.schedules.config import ScheduleConfig
from tfc.temporal.schedules.data_retention import DATA_RETENTION_SCHEDULES
from tfc.temporal.schedules.demo_seeding import DEMO_SEEDING_SCHEDULES
from tfc.temporal.schedules.deployment_telemetry import (
    DEPLOYMENT_TELEMETRY_SCHEDULES,
)
from tfc.temporal.schedules.enterprise_heartbeat import (
    ENTERPRISE_HEARTBEAT_SCHEDULES,
)
from tfc.temporal.schedules.env_hub_upstream import (
    ENV_HUB_UPSTREAM_SCHEDULES,
)
from tfc.temporal.schedules.integrations import INTEGRATION_SCHEDULES
from tfc.temporal.schedules.managed_tool_pricing import (
    MANAGED_TOOL_PRICING_SCHEDULES,
)
from tfc.temporal.schedules.marketplace import MARKETPLACE_SCHEDULES
from tfc.temporal.schedules.model_hub import MODEL_HUB_SCHEDULES
from tfc.temporal.schedules.omega_host_events import OMEGA_HOST_EVENT_SCHEDULES
from tfc.temporal.schedules.omega_hub import HUB_SCHEDULES
from tfc.temporal.schedules.outbox_cdc import OUTBOX_CDC_SCHEDULES
from tfc.temporal.schedules.retention import RETENTION_SCHEDULES
from tfc.temporal.schedules.saml import SAML_SCHEDULES
from tfc.temporal.schedules.simulate import SIMULATE_SCHEDULES
from tfc.temporal.schedules.simulate_stranded import SIMULATE_STRANDED_SCHEDULES
from tfc.temporal.schedules.sql_workbench import SQL_WORKBENCH_SCHEDULES
from tfc.temporal.schedules.tracer import TRACER_SCHEDULES
from tfc.temporal.schedules.waitlist import WAITLIST_SCHEDULES
from tfc.temporal.schedules.webhooks import (
    WEBHOOKS_SCHEDULE_IDS,
    WEBHOOKS_SCHEDULES,
    webhooks_schedules,
    webhooks_schedules_enabled,
)

# All schedules to be registered
ALL_SCHEDULES = [
    *DEMO_SEEDING_SCHEDULES,
    *MODEL_HUB_SCHEDULES,
    *TRACER_SCHEDULES,
    *SIMULATE_SCHEDULES,
    *SIMULATE_STRANDED_SCHEDULES,
    *ENV_HUB_UPSTREAM_SCHEDULES,
    *INTEGRATION_SCHEDULES,
    *BILLING_SCHEDULES,
    *MANAGED_TOOL_PRICING_SCHEDULES,
    *AGENTCC_ALERT_SCHEDULES,
    *AGENTCC_KEY_NOTICE_SCHEDULES,
    *AGENTCC_MANAGED_SCHEDULES,
    *AGENTCC_KEY_ROTATION_SCHEDULES,
    *AGENTCC_MCP_APPROVAL_SCHEDULES,
    *AGENTCC_MCP_CREDENTIAL_SCHEDULES,
    *AGENTCC_MCP_REVISION_SCHEDULES,
    *MARKETPLACE_SCHEDULES,
    *AGENTCC_RETENTION_SCHEDULES,
    *AGENTCC_WEBHOOK_SCHEDULES,
    *DATA_RETENTION_SCHEDULES,
    *RETENTION_SCHEDULES,
    *DEPLOYMENT_TELEMETRY_SCHEDULES,
    *ENTERPRISE_HEARTBEAT_SCHEDULES,
    # Empty unless FI_CDC_MODE=outbox (the standalone install).
    *OUTBOX_CDC_SCHEDULES,
    *SAML_SCHEDULES,
    *SQL_WORKBENCH_SCHEDULES,
    # Empty unless FI_ATTACHMENTS_ENABLED=true.
    *ATTACHMENT_SCHEDULES,
    *ATTACHMENT_LIFECYCLE_SCHEDULES,
    # Omega host events: membership and user revocations and workspace and organization
    # purges to Omega EE; hourly clean-up only where Omega is not configured.
    *OMEGA_HOST_EVENT_SCHEDULES,
    *WAITLIST_SCHEDULES,
    # Workflow schedules on the ``webhooks`` queue, which the embedded and
    # all-queues workers poll; on hosted, opt in via WEBHOOKS_SCHEDULES_ENABLED=true.
    *webhooks_schedules(),
    *(
        HUB_SCHEDULES
        if importlib.util.find_spec("omega_rollout.hub_gate") is not None
        else []
    ),
]


def get_all_schedules(
    base_schedules: list[ScheduleConfig] | None = None,
) -> list[ScheduleConfig]:
    """Return all static schedules merged with optional EE Cloud schedules.

    Deduplicates by ``schedule_id`` while preserving registration order.
    Re-evaluates webhooks schedule enablement at call time so hosted installs
    only register webhooks schedules when ``WEBHOOKS_SCHEDULES_ENABLED=true``.
    """
    using_default_base = base_schedules is None or base_schedules is ALL_SCHEDULES
    raw_base = list(ALL_SCHEDULES if base_schedules is None else base_schedules)
    if using_default_base:
        if webhooks_schedules_enabled():
            raw_base.extend(WEBHOOKS_SCHEDULES)
        else:
            raw_base = [
                cfg for cfg in raw_base if cfg.schedule_id not in WEBHOOKS_SCHEDULE_IDS
            ]
    merged: list[ScheduleConfig] = []
    seen_ids: set[str] = set()
    for cfg in [
        *raw_base,
        *get_ee_cloud_schedules(),
    ]:
        if cfg.schedule_id in seen_ids:
            continue
        seen_ids.add(cfg.schedule_id)
        merged.append(cfg)
    return merged


# Manager functions
from tfc.temporal.schedules.manager import (  # noqa: E402  # Async + sync wrappers
    STALE_TASK_RUNNER_PAUSE_MARKER,
    a_create_or_update_schedule,
    a_create_schedule,
    a_delete_schedule,
    a_describe_schedule,
    a_list_schedules,
    a_pause_schedule,
    a_reconcile_stale_task_runner_schedules,
    a_register_schedules,
    a_schedule_exists,
    a_trigger_schedule,
    a_unpause_schedule,
    a_update_schedule,
    create_schedule,
    delete_schedule,
    delete_schedule_async,
    describe_schedule,
    list_schedules,
    list_schedules_async,
    pause_schedule,
    reconcile_stale_task_runner_schedules,
    register_schedules,
    register_schedules_async,
    schedule_exists,
    trigger_schedule,
    unpause_schedule,
    update_schedule,
)

__all__ = [
    # Config (no temporalio)
    "ScheduleConfig",
    "MODEL_HUB_SCHEDULES",
    "TRACER_SCHEDULES",
    "SIMULATE_SCHEDULES",
    "SIMULATE_STRANDED_SCHEDULES",
    "INTEGRATION_SCHEDULES",
    "BILLING_SCHEDULES",
    "MANAGED_TOOL_PRICING_SCHEDULES",
    "AGENTCC_KEY_NOTICE_SCHEDULES",
    "AGENTCC_MANAGED_SCHEDULES",
    "AGENTCC_MCP_APPROVAL_SCHEDULES",
    "get_ee_cloud_schedules",
    "get_all_schedules",
    "MARKETPLACE_SCHEDULES",
    "AGENTCC_RETENTION_SCHEDULES",
    "AGENTCC_WEBHOOK_SCHEDULES",
    "DATA_RETENTION_SCHEDULES",
    "RETENTION_SCHEDULES",
    "DEPLOYMENT_TELEMETRY_SCHEDULES",
    "ALL_SCHEDULES",
    "SAML_SCHEDULES",
    "SQL_WORKBENCH_SCHEDULES",
    "STALE_TASK_RUNNER_PAUSE_MARKER",
    "WAITLIST_SCHEDULES",
    # Async functions (a_ prefix)
    "a_schedule_exists",
    "a_reconcile_stale_task_runner_schedules",
    "a_create_schedule",
    "a_update_schedule",
    "a_delete_schedule",
    "a_pause_schedule",
    "a_unpause_schedule",
    "a_trigger_schedule",
    "a_describe_schedule",
    "a_list_schedules",
    "a_create_or_update_schedule",
    "a_register_schedules",
    # Sync wrappers
    "schedule_exists",
    "create_schedule",
    "update_schedule",
    "delete_schedule",
    "pause_schedule",
    "unpause_schedule",
    "trigger_schedule",
    "describe_schedule",
    "list_schedules",
    "reconcile_stale_task_runner_schedules",
    "register_schedules",
    # Legacy aliases
    "register_schedules_async",
    "delete_schedule_async",
    "list_schedules_async",
]
