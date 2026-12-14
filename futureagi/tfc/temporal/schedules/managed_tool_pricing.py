"""Temporal schedule for managed-tool price card sync (OME-1596 AC3)."""

from tfc.temporal.drop_in import temporal_activity
from tfc.temporal.schedules.config import ScheduleConfig


@temporal_activity(
    name="sync_managed_tool_price_cards_activity",
    time_limit=120,
    queue="default",
)
def sync_managed_tool_price_cards_activity() -> dict:
    from agentcc.services.managed_tool_pricing import sync_managed_tool_price_cards

    return sync_managed_tool_price_cards()


MANAGED_TOOL_PRICING_SCHEDULES: list[ScheduleConfig] = [
    ScheduleConfig(
        schedule_id="agentcc-managed-tool-pricing-sync",
        activity_name="sync_managed_tool_price_cards_activity",
        interval_seconds=21600,
        queue="default",
        description="Sync verified 26-vendor managed MCP tool price cards (0% default markup)",
    ),
]
