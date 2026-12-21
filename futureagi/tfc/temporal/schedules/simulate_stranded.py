"""Stranded simulate and optimiser runs sweep schedule."""

from tfc.temporal.schedules.config import ScheduleConfig

SIMULATE_STRANDED_SCHEDULES: list[ScheduleConfig] = [
    ScheduleConfig(
        schedule_id="sweep-stranded-simulate-runs",
        activity_name="sweep_stranded_simulate_runs",
        interval_seconds=300,
        queue="default",
        description="Mark simulation and optimizer runs stranded by worker or database loss as failed",
    ),
]
