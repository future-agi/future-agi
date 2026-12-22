from __future__ import annotations

from django.db import close_old_connections

from tfc.temporal.drop_in import temporal_activity

__all__ = ["tick_suite_schedules"]


@temporal_activity(time_limit=240, max_retries=0, queue="default")
def tick_suite_schedules() -> dict[str, int]:
    """Record finished scheduled suite runs and launch every schedule's due slot."""
    from simulate.services.suite_schedules import tick

    close_old_connections()
    try:
        return tick()
    finally:
        close_old_connections()
