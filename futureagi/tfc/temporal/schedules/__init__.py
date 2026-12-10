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
from tfc.temporal.schedules.agentcc_alerts import AGENTCC_ALERT_SCHEDULES
from tfc.temporal.schedules.agentcc_batches import AGENTCC_BATCH_SCHEDULES
from tfc.temporal.schedules.agentcc_managed import AGENTCC_MANAGED_SCHEDULES
from tfc.temporal.schedules.agentcc_managed_tool_pricing import (
    AGENTCC_MANAGED_TOOL_PRICING_SCHEDULES,
)
from tfc.temporal.schedules.agentcc_mcp_credentials import (
    AGENTCC_MCP_CREDENTIAL_SCHEDULES,
)
from tfc.temporal.schedules.agentcc_mcp_revisions import (
    AGENTCC_MCP_REVISION_SCHEDULES,
)
from tfc.temporal.schedules.agentcc_retention import AGENTCC_RETENTION_SCHEDULES
from tfc.temporal.schedules.billing import BILLING_SCHEDULES
from tfc.temporal.schedules.config import ScheduleConfig
from tfc.temporal.schedules.demo_seeding import DEMO_SEEDING_SCHEDULES
from tfc.temporal.schedules.deployment_telemetry import (
    DEPLOYMENT_TELEMETRY_SCHEDULES,
)
from tfc.temporal.schedules.enterprise_heartbeat import (
    ENTERPRISE_HEARTBEAT_SCHEDULES,
)
from tfc.temporal.schedules.integrations import INTEGRATION_SCHEDULES
from tfc.temporal.schedules.marketplace import MARKETPLACE_SCHEDULES
from tfc.temporal.schedules.model_hub import MODEL_HUB_SCHEDULES

# Config (no temporalio)
from tfc.temporal.schedules.omega_host_events import OMEGA_HOST_EVENT_SCHEDULES
from tfc.temporal.schedules.omega_hub import HUB_SCHEDULES
from tfc.temporal.schedules.outbox_cdc import OUTBOX_CDC_SCHEDULES
from tfc.temporal.schedules.retention import RETENTION_SCHEDULES
from tfc.temporal.schedules.saml import SAML_SCHEDULES
from tfc.temporal.schedules.simulate import SIMULATE_SCHEDULES
from tfc.temporal.schedules.sql_workbench import SQL_WORKBENCH_SCHEDULES
from tfc.temporal.schedules.tracer import TRACER_SCHEDULES
from tfc.temporal.schedules.webhooks import WEBHOOKS_SCHEDULES

# All schedules to be registered
ALL_SCHEDULES = [
    *DEMO_SEEDING_SCHEDULES,
    *MODEL_HUB_SCHEDULES,
    *TRACER_SCHEDULES,
    *SIMULATE_SCHEDULES,
    *INTEGRATION_SCHEDULES,
    *BILLING_SCHEDULES,
    *MARKETPLACE_SCHEDULES,
    *RETENTION_SCHEDULES,
    *DEPLOYMENT_TELEMETRY_SCHEDULES,
    *ENTERPRISE_HEARTBEAT_SCHEDULES,
    # Omega Hub operations (READINESS 3.20).
    *HUB_SCHEDULES,
    # FA -> Omega EE revocation events (READINESS 1.2a).
    *OMEGA_HOST_EVENT_SCHEDULES,
    *AGENTCC_MANAGED_SCHEDULES,
    *AGENTCC_MANAGED_TOOL_PRICING_SCHEDULES,
    *AGENTCC_RETENTION_SCHEDULES,
    *AGENTCC_MCP_REVISION_SCHEDULES,
    *AGENTCC_MCP_CREDENTIAL_SCHEDULES,
    # Email alert evaluator (every minute) and webhook delivery (every 30 s).
    *AGENTCC_ALERT_SCHEDULES,
    # Console batches: batch.completed once and the minted key revoked (every minute).
    *AGENTCC_BATCH_SCHEDULES,
    # Empty unless FI_CDC_MODE=outbox (the standalone install).
    *OUTBOX_CDC_SCHEDULES,
    *SAML_SCHEDULES,
    *WEBHOOKS_SCHEDULES,
    *SQL_WORKBENCH_SCHEDULES,
]

# Manager functions
from tfc.temporal.schedules.manager import (  # noqa: E402  # Async + sync wrappers
    a_create_or_update_schedule,
    a_create_schedule,
    a_delete_schedule,
    a_describe_schedule,
    a_list_schedules,
    a_pause_schedule,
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
    "INTEGRATION_SCHEDULES",
    "BILLING_SCHEDULES",
    "MARKETPLACE_SCHEDULES",
    "RETENTION_SCHEDULES",
    "DEPLOYMENT_TELEMETRY_SCHEDULES",
    "HUB_SCHEDULES",
    "AGENTCC_MANAGED_SCHEDULES",
    "AGENTCC_MANAGED_TOOL_PRICING_SCHEDULES",
    "AGENTCC_RETENTION_SCHEDULES",
    "AGENTCC_MCP_REVISION_SCHEDULES",
    "AGENTCC_MCP_CREDENTIAL_SCHEDULES",
    "AGENTCC_ALERT_SCHEDULES",
    "AGENTCC_BATCH_SCHEDULES",
    "ALL_SCHEDULES",
    "SAML_SCHEDULES",
    "WEBHOOKS_SCHEDULES",
    "SQL_WORKBENCH_SCHEDULES",
    # Async functions (a_ prefix)
    "a_schedule_exists",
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
    "register_schedules",
    # Legacy aliases
    "register_schedules_async",
    "delete_schedule_async",
    "list_schedules_async",
]
