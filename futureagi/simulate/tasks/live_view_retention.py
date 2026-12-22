"""Periodic retention pruning for high-volume Simulation Live View event rows."""

from __future__ import annotations

from django.db import close_old_connections

from tfc.temporal.drop_in import temporal_activity

__all__ = ["prune_old_live_view_events"]


@temporal_activity(time_limit=300, max_retries=0, queue="default")
def prune_old_live_view_events() -> dict[str, int]:
    """Delete aged heartbeat and scenario_turn event rows for terminal hosted harness jobs."""
    from simulate.services.live_view_retention import prune_old_live_view_events_rows

    close_old_connections()
    try:
        return prune_old_live_view_events_rows()
    finally:
        close_old_connections()
