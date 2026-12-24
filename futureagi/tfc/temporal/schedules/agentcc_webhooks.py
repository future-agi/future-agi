"""Temporal schedules for gateway outbound webhook delivery and maintenance."""

import structlog

from tfc.temporal.drop_in import temporal_activity
from tfc.temporal.schedules.config import ScheduleConfig

logger = structlog.get_logger(__name__)

# The events of one webhook that one schedule run sends at most; the rest wait for
# the next run.
WEBHOOK_EVENTS_PER_RUN = 500


@temporal_activity(time_limit=120, queue="default", max_retries=0)
def deliver_agentcc_webhook_events_activity():
    """Deliver due pending gateway outbound webhook events."""
    from agentcc.services.webhook_delivery import (
        RUN_SEND_SECONDS,
        deliver_webhook_events,
    )

    result = deliver_webhook_events(
        limit=WEBHOOK_EVENTS_PER_RUN, max_seconds=RUN_SEND_SECONDS
    )
    logger.info(
        "agentcc_webhook_delivery_activity_completed",
        delivered=result.get("delivered", 0),
        failed=result.get("failed", 0),
    )
    return result


@temporal_activity(time_limit=120, queue="default", max_retries=0)
def deliver_agentcc_webhook_event_activity(event_id):
    """Deliver one webhook event now (started by the console's Try again)."""
    from agentcc.services.webhook_delivery import deliver_webhook_events

    return deliver_webhook_events(event_ids=[event_id], limit=1)


@temporal_activity(time_limit=300, queue="default")
def maintain_agentcc_webhook_events_activity():
    """Expire aged pending webhook events and cancel events for inactive/deleted webhooks."""
    from agentcc.services.webhook_hygiene import maintain_webhook_events

    result = maintain_webhook_events()
    logger.info(
        "agentcc_webhook_maintenance_activity_completed",
        expired=result.get("expired", 0),
        cancelled=result.get("cancelled", 0),
    )
    return result


AGENTCC_WEBHOOK_SCHEDULES: list[ScheduleConfig] = [
    ScheduleConfig(
        schedule_id="agentcc-webhook-delivery",
        activity_name="deliver_agentcc_webhook_events_activity",
        interval_seconds=30,
        queue="default",
        description="Deliver due pending gateway outbound webhook events off the log-ingest path",
    ),
    ScheduleConfig(
        schedule_id="agentcc-webhook-maintenance",
        activity_name="maintain_agentcc_webhook_events_activity",
        interval_seconds=3600,
        catchup_window_seconds=3600,
        queue="default",
        description="Expire stale pending gateway webhook events and dead-letter events of deleted/inactive webhooks",
    ),
]
