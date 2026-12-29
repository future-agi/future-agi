from __future__ import annotations

from django.db import close_old_connections

from tfc.temporal.drop_in import temporal_activity

__all__ = ["reconcile_sandbox_slots_task"]


@temporal_activity(
    name="reconcile_sandbox_slots",
    time_limit=120,
    max_retries=0,
    queue="default",
)
def reconcile_sandbox_slots_task() -> dict[str, int]:
    from simulate.services.sandbox_admission import reconcile_sandbox_slots

    close_old_connections()
    try:
        return reconcile_sandbox_slots()
    finally:
        close_old_connections()
