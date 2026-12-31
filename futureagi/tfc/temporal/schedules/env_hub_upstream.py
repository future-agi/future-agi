"""Temporal schedules for Env Hub upstream pin indexing, health, warming, and eviction."""

from __future__ import annotations

import os

from django.conf import settings as django_settings
from temporalio.client import ScheduleOverlapPolicy

from tfc.temporal.schedules.config import ScheduleConfig

# Keep this config module free of `simulate` imports. `tfc.temporal` imports
# schedules while the worker registry imports activity modules; importing the
# activities here would create a cycle during Django startup.
DISCOVER_UPSTREAM = "env_hub.upstream.discover"
HEALTH_CHECK_UPSTREAM = "env_hub.upstream.health"
WARM_TIER1_UPSTREAM = "env_hub.upstream.warm"
EVICT_UPSTREAM = "env_hub.upstream.evict"
SWEEP_STALE_UPSTREAM = "env_hub.upstream.sweep_stale"

_TRUTHY_STRINGS: frozenset[str] = frozenset({"1", "true", "yes", "on"})


def _upstream_import_enabled() -> bool:
    if django_settings.configured and hasattr(django_settings, "ENV_HUB_UPSTREAM_IMPORT"):
        return bool(getattr(django_settings, "ENV_HUB_UPSTREAM_IMPORT"))
    raw_env = os.environ.get("ENV_HUB_UPSTREAM_IMPORT")
    if raw_env is not None and raw_env.strip():
        return raw_env.strip().lower() in _TRUTHY_STRINGS
    return False


_SCHEDULES_PAUSED = not _upstream_import_enabled()

ENV_HUB_UPSTREAM_SCHEDULES: list[ScheduleConfig] = [
    ScheduleConfig(
        schedule_id="env-hub-upstream-discover",
        activity_name=DISCOVER_UPSTREAM,
        interval_seconds=3600,
        jitter_seconds=120,
        queue="tasks_s",
        overlap_policy=ScheduleOverlapPolicy.SKIP,
        paused=_SCHEDULES_PAUSED,
        description="Hourly discovery of pinned upstream RL environments across configured sources",
    ),
    ScheduleConfig(
        schedule_id="env-hub-upstream-health",
        activity_name=HEALTH_CHECK_UPSTREAM,
        interval_seconds=21600,
        jitter_seconds=300,
        queue="tasks_s",
        overlap_policy=ScheduleOverlapPolicy.SKIP,
        paused=_SCHEDULES_PAUSED,
        description="Probe due upstream pins every 6 hours with 10% blast-radius guard",
    ),
    ScheduleConfig(
        schedule_id="env-hub-upstream-warm",
        activity_name=WARM_TIER1_UPSTREAM,
        cron_expression="15 2 * * *",
        catchup_window_seconds=3600,
        queue="tasks_s",
        overlap_policy=ScheduleOverlapPolicy.SKIP,
        paused=_SCHEDULES_PAUSED,
        description="Nightly warm pass requesting materialization for unsealed Tier 1 pins",
    ),
    ScheduleConfig(
        schedule_id="env-hub-upstream-evict",
        activity_name=EVICT_UPSTREAM,
        cron_expression="45 3 * * *",
        catchup_window_seconds=3600,
        queue="tasks_s",
        overlap_policy=ScheduleOverlapPolicy.SKIP,
        paused=_SCHEDULES_PAUSED,
        description="Daily cold Tier 2 identification and aged tombstone hard-deletion",
    ),
    ScheduleConfig(
        schedule_id="env-hub-upstream-sweep-stale",
        activity_name=SWEEP_STALE_UPSTREAM,
        interval_seconds=600,
        jitter_seconds=30,
        queue="tasks_s",
        overlap_policy=ScheduleOverlapPolicy.SKIP,
        paused=_SCHEDULES_PAUSED,
        description="Sweep stale materializing/certifying upstream pins every 10 minutes",
    ),
]

__all__ = [
    "DISCOVER_UPSTREAM",
    "ENV_HUB_UPSTREAM_SCHEDULES",
    "EVICT_UPSTREAM",
    "HEALTH_CHECK_UPSTREAM",
    "SWEEP_STALE_UPSTREAM",
    "WARM_TIER1_UPSTREAM",
]
