from __future__ import annotations

from django.db import close_old_connections

from tfc.temporal.drop_in import temporal_activity

__all__ = ["sweep_stranded_simulate_runs"]


# No retry: each category settles runs independently and the next scheduled
# pass retries anything skipped during a transient Temporal or DB outage.
@temporal_activity(time_limit=300, max_retries=0, queue="default")
def sweep_stranded_simulate_runs() -> dict[str, dict[str, int]]:
    """Sweep simulation and optimizer runs left active after worker or DB loss."""
    from simulate.services.stranded_runs_sweep import sweep_stranded_runs

    close_old_connections()
    try:
        return sweep_stranded_runs()
    finally:
        close_old_connections()
