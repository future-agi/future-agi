"""Temporal schedules for Env Hub upstream pin indexing, health, warming, and eviction."""

from __future__ import annotations

from temporalio.client import ScheduleOverlapPolicy

from tfc.temporal.schedules.config import ScheduleConfig

# Keep this config module free of `simulate` imports. `tfc.temporal` imports
# schedules while the worker registry imports activity modules; importing the
# activities here would create a cycle during Django startup.
DISCOVER_UPSTREAM = "env_hub.upstream.discover"
HEALTH_CHECK_UPSTREAM = "env_hub.upstream.health"
WARM_TIER1_UPSTREAM = "env_hub.upstream.warm"
EVICT_UPSTREAM = "env_hub.upstream.evict"

ENV_HUB_UPSTREAM_SCHEDULES: list[ScheduleConfig] = [
    ScheduleConfig(
        schedule_id="env-hub-upstream-discover",
        activity_name=DISCOVER_UPSTREAM,
        interval_seconds=3600,
        jitter_seconds=120,
        queue="tasks_s",
        overlap_policy=ScheduleOverlapPolicy.SKIP,
        description="Hourly discovery of pinned upstream RL environments across configured sources",
    ),
    ScheduleConfig(
        schedule_id="env-hub-upstream-health",
        activity_name=HEALTH_CHECK_UPSTREAM,
        interval_seconds=21600,
        jitter_seconds=300,
        queue="tasks_s",
        overlap_policy=ScheduleOverlapPolicy.SKIP,
        description="Probe due upstream pins every 6 hours with 10% blast-radius guard",
    ),
    ScheduleConfig(
        schedule_id="env-hub-upstream-warm",
        activity_name=WARM_TIER1_UPSTREAM,
        cron_expression="15 2 * * *",
        catchup_window_seconds=3600,
        queue="tasks_s",
        overlap_policy=ScheduleOverlapPolicy.SKIP,
        description="Nightly warm pass requesting materialization for unsealed Tier 1 pins",
    ),
    ScheduleConfig(
        schedule_id="env-hub-upstream-evict",
        activity_name=EVICT_UPSTREAM,
        cron_expression="45 3 * * *",
        catchup_window_seconds=3600,
        queue="tasks_s",
        overlap_policy=ScheduleOverlapPolicy.SKIP,
        description="Daily cold Tier 2 identification and aged tombstone hard-deletion",
    ),
]

__all__ = [
    "DISCOVER_UPSTREAM",
    "ENV_HUB_UPSTREAM_SCHEDULES",
    "EVICT_UPSTREAM",
    "HEALTH_CHECK_UPSTREAM",
    "WARM_TIER1_UPSTREAM",
]
