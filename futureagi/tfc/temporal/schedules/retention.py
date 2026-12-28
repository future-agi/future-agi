import structlog

from tfc.temporal.drop_in import temporal_activity
from tfc.temporal.schedules.config import ScheduleConfig

logger = structlog.get_logger(__name__)


def _start_due_retention_windows() -> None:
    """Start the shorter windows whose waiting time has ended, and end
    single sign-on whose post-Security-Pack grace has expired.

    Storage is charged by the window in force, and Security Pack end notices
    name a date, so both take effect on their day also while no data is deleted.
    """
    try:
        from ee.cloud.billing.entitlements_v2 import end_due_single_sign_on
    except ImportError:
        end_due_single_sign_on = None
    if end_due_single_sign_on is not None:
        try:
            end_due_single_sign_on()
        except Exception:  # noqa: BLE001 - tried again the next night
            logger.exception("single_sign_on_after_the_pack_not_ended")

    try:
        from ee.cloud.billing.billing_v2_views import promote_due_retention_changes
    except ImportError:
        return
    try:
        promote_due_retention_changes()
    except Exception:  # noqa: BLE001 - tried again the next night
        logger.exception("retention_due_windows_failed")


def _job_only_counts() -> bool:
    """Whether the job of Cloud says that this run counts and changes nothing.

    Its own answer (``RETENTION_DRY_RUN_ENABLED``), so that both always agree. A job
    that has none may hide rows.
    """
    try:
        from ee.cloud.tasks.retention import _retention_dry_run_enabled
    except ImportError:
        return False
    return bool(_retention_dry_run_enabled())


_SKIPPED_DETAIL = (
    "Trace and plan-window retention deletion did not run: this build has no "
    "optional retention package. Other daily jobs apply the retention windows an "
    "organization chose for eval results, simulation recordings and gateway logs."
)


@temporal_activity(time_limit=7200, queue="default")
def soft_delete_expired_data_activity():
    """Hide data past its days, only where ``RETENTION_DELETES_DATA`` is on."""
    from tfc.retention_switch import retention_deletes

    try:
        from ee.usage.tasks.retention import soft_delete_expired_data
    except ImportError:
        soft_delete_expired_data = None

    if soft_delete_expired_data is None:
        logger.warning(
            "soft_delete_activity_skipped",
            dependency="ee.usage.tasks.retention",
            reason="retention_dependency_unavailable",
            detail=_SKIPPED_DETAIL,
        )
        return {}

    if not retention_deletes() and not _job_only_counts():
        _start_due_retention_windows()
        logger.info(
            "soft_delete_activity_skipped",
            reason="retention_deletes_data_not_on",
            detail=(
                "Expired data stays visible until RETENTION_DELETES_DATA=true; "
                "manage.py retention_report shows it."
            ),
        )
        return {}

    result = soft_delete_expired_data()
    total = sum(sum(counts.values()) for counts in result.values())
    logger.info(
        "soft_delete_activity_completed",
        orgs_affected=len(result),
        total_rows=total,
    )
    return result


@temporal_activity(time_limit=14400, queue="default")
def hard_delete_expired_data_activity():
    try:
        from ee.usage.tasks.retention import hard_delete_expired_data
    except ImportError:
        hard_delete_expired_data = None

    if hard_delete_expired_data is None:
        logger.warning(
            "hard_delete_activity_skipped",
            dependency="ee.usage.tasks.retention",
            reason="retention_dependency_unavailable",
            detail=_SKIPPED_DETAIL,
        )
        return {}

    result = hard_delete_expired_data()
    total = sum(result.values())
    logger.info(
        "hard_delete_activity_completed",
        data_types_affected=len(result),
        total_rows=total,
    )
    return result


RETENTION_SCHEDULES: list[ScheduleConfig] = [
    ScheduleConfig(
        schedule_id="retention-soft-delete",
        activity_name="soft_delete_expired_data_activity",
        interval_seconds=86400,
        queue="default",
        description="Soft-delete data older than org retention period (daily)",
    ),
    ScheduleConfig(
        schedule_id="retention-hard-delete",
        activity_name="hard_delete_expired_data_activity",
        interval_seconds=604800,
        queue="default",
        description="Hard-delete data soft-deleted >90 days ago (weekly)",
    ),
]
