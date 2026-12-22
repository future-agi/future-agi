"""Periodic recovery for queued hosted harness runs whose workflow never started."""

from __future__ import annotations

from django.db import close_old_connections

from tfc.temporal.drop_in import temporal_activity

__all__ = ["sweep_orphaned_queued_harness_runs"]


@temporal_activity(time_limit=300, max_retries=0, queue="default")
def sweep_orphaned_queued_harness_runs() -> dict[str, int]:
    """Re-dispatch queued hosted harness runs older than 2 minutes without a workflow."""
    from simulate.services.harness_submit import sweep_orphaned_queued_runs

    close_old_connections()
    try:
        return sweep_orphaned_queued_runs()
    finally:
        close_old_connections()
