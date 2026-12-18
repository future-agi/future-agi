"""Temporal activity for the hourly trajectory store canary report.

The ``trajectory-canary-report`` schedule runs
``tracer.trajectory_canary_report``. It reads only (ClickHouse SELECT
statements, the collectors' /healthz and the usage log) and posts its alerts;
it never deletes or changes stored data.
"""

from __future__ import annotations

from tfc.temporal.drop_in import temporal_activity


@temporal_activity(
    name="tracer.trajectory_canary_report",
    queue="tasks_s",
    time_limit=30 * 60,
    max_retries=0,
)
def trajectory_canary_report() -> dict:
    """Hourly canary report; a no-op while FI_TRAJECTORY_CANARY_PROJECTS is
    empty (the default)."""
    from tracer.services.clickhouse.v2.trajectory_canary import run_scheduled

    return run_scheduled()
