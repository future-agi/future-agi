"""Retention schedules for org-configured eval results and simulation recordings."""

import structlog

from tfc.temporal.drop_in import temporal_activity
from tfc.temporal.schedules.config import ScheduleConfig

logger = structlog.get_logger(__name__)


@temporal_activity(time_limit=7200, queue="default")
def enforce_org_data_retention_activity():
    """Enforce saved org retention windows for eval results and simulation recordings,
    or count what they would delete."""
    from ee.usage.services.data_retention_enforcement import enforce_org_data_retention
    from tfc.retention_switch import retention_deletes

    result = enforce_org_data_retention()
    eval_deleted = sum(
        counts.get("eval_results", 0)
        for counts in result.get("eval_results", {}).values()
    )
    rec_scrubbed = sum(
        counts.get("scrubbed_rows", 0)
        for counts in result.get("simulation_recordings", {}).values()
    )
    logger.info(
        "org_data_retention_activity_completed",
        only_counted=not retention_deletes(),
        eval_results_deleted=eval_deleted,
        simulation_recordings_scrubbed=rec_scrubbed,
    )
    return result


DATA_RETENTION_SCHEDULES: list[ScheduleConfig] = [
    ScheduleConfig(
        schedule_id="org-data-retention-enforcement",
        activity_name="enforce_org_data_retention_activity",
        interval_seconds=86400,
        catchup_window_seconds=86400,
        queue="default",
        description=(
            "Enforce org retention windows for eval results and simulation "
            "recordings (daily)"
        ),
    ),
]
