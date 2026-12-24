"""Regression alerts for scheduled suite runs, sent through the platform's alert email."""

from __future__ import annotations

import structlog
from django.conf import settings

from accounts.models.organization_membership import OrganizationMembership
from simulate.models.suite_schedule import SuiteScheduleRun
from tfc.utils.email import email_helper
from tfc.utils.email_unsubscribe import SUITE_SCHEDULE_ALERTS

logger = structlog.get_logger(__name__)


def alert_recipients(entry: SuiteScheduleRun) -> list[str]:
    """The schedule's creator, while still an active member of its organization."""
    schedule = entry.schedule
    user = schedule.created_by
    if user is None or not user.is_active or not user.email:
        return []
    member = OrganizationMembership.no_workspace_objects.filter(
        user=user, organization_id=schedule.organization_id, is_active=True
    ).exists()
    return [user.email] if member else []


def regression_message(entry: SuiteScheduleRun) -> str:
    from simulate.services.harness_environment import environment_name

    schedule = entry.schedule
    return (
        f"The scheduled run of suite '{schedule.named_suite.name}' in "
        f"'{environment_name(schedule.environment)}' passed {entry.pass_rate}% of "
        f"scored calls, down from {entry.previous_pass_rate}% on the previous "
        f"scheduled run (alert threshold: {schedule.regression_threshold_pts} points)."
    )


def alert_regression(entry: SuiteScheduleRun) -> None:
    """Best effort: a failed send never fails the result sync."""
    recipients = alert_recipients(entry)
    if not recipients:
        return
    schedule = entry.schedule
    try:
        email_helper(
            mail_subject=f"[WARNING] Scheduled run regressed: {schedule.named_suite.name}",
            template_name="alert_user.html",
            template_data={
                "alert_name": f"Schedule for {schedule.named_suite.name}",
                "alert_message": regression_message(entry),
                "alert_type": "warning",
                "alert_url": (
                    f"{settings.APP_BASE_URL}/dashboard/simulate/environments/"
                    f"{schedule.environment_id}"
                ),
                "alert_action": "Open environment",
                "alert_hint": (
                    "Open the environment to see the scheduled run and compare it "
                    "with earlier runs."
                ),
            },
            to_email_list=recipients,
            notification_category=SUITE_SCHEDULE_ALERTS,
        )
    except Exception:
        logger.exception("suite_schedule_alert_failed", entry=str(entry.id))
