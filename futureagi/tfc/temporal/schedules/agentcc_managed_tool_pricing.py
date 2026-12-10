"""Scheduled daily refresh for platform-managed MCP tool pricing rates."""

from __future__ import annotations

import os

import structlog

from tfc.temporal.drop_in import temporal_activity
from tfc.temporal.schedules.config import ScheduleConfig

logger = structlog.get_logger(__name__)


@temporal_activity(time_limit=600, queue="default")
def sync_managed_tool_pricing_activity():
    """Refresh non-custom ManagedToolPriceRate rows from canonical defaults and optional feed."""
    from agentcc.services.managed_tool_pricing import (
        load_rates_from_json_source,
        seed_default_managed_tool_rates,
        sync_managed_tool_rates,
    )

    result = seed_default_managed_tool_rates(force=False)
    feed_source = (os.environ.get("MANAGED_TOOL_PRICING_FEED_URL") or "").strip()
    if feed_source:
        entries = load_rates_from_json_source(feed_source)
        feed_res = sync_managed_tool_rates(entries, force=False)
        result = {
            "created": result["created"] + feed_res["created"],
            "updated": result["updated"] + feed_res["updated"],
            "skipped_custom": result["skipped_custom"] + feed_res["skipped_custom"],
            "stale": feed_res["stale"],
        }
    logger.info("agentcc_managed_tool_pricing_synced", **result)
    return result


AGENTCC_MANAGED_TOOL_PRICING_SCHEDULES: list[ScheduleConfig] = [
    ScheduleConfig(
        schedule_id="agentcc-managed-tool-pricing-sync",
        activity_name="sync_managed_tool_pricing_activity",
        interval_seconds=86400,
        catchup_window_seconds=86400,
        queue="default",
        description="Sync platform-managed MCP tool pricing rates daily (preserves custom overrides)",
    ),
]
