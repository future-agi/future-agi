"""Launch waitlist safety net: release after the runtime switch, report, retry the outbox."""

from tfc.temporal.schedules.config import ScheduleConfig

WAITLIST_SCHEDULES = [
    ScheduleConfig(
        schedule_id="waitlist-sweep",
        activity_name="waitlist_sweep_activity",
        interval_seconds=60,
        queue="default",
        description="Launch waitlist release, credential report and outbox retries",
    ),
]
