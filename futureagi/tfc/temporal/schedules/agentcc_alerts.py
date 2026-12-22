"""Schedules and activities for gateway email alerts and webhook deliveries (R7-ALERTS).

- ``agentcc-alerts-evaluator`` (every minute): evaluates error.rate_spike,
  latency.spike and cost.threshold from each org's request logs and sends every
  alert's pending events, including the ones a cooldown, a provider failure or a
  failed Temporal start left behind (agentcc.services.alert_dispatcher).
- ``agentcc-webhook-delivery`` (every 30 s): delivers pending webhook events
  whose next_retry_at is due, with the 30 s doubling backoff, and marks the
  ones that were due over 24 hours ago as failed
  (agentcc.services.webhook_delivery).

Two activities are started on demand, off the request thread:
``dispatch_agentcc_email_alerts_activity`` by log ingestion after it records a
request-level event, and ``deliver_agentcc_webhook_event_activity`` by the
console's Retry.
"""

import structlog

from tfc.temporal.drop_in import temporal_activity
from tfc.temporal.schedules.config import ScheduleConfig

logger = structlog.get_logger(__name__)

# While a run is going, its schedule starts no other one
# (ScheduleOverlapPolicy.SKIP). Each run stops starting sends well before its
# limit: DELIVERY_SEND_SECONDS here, EVALUATOR_SEND_SECONDS in the dispatcher.
EVALUATOR_TIME_LIMIT = 120
DELIVERY_TIME_LIMIT = 120
# Due webhook events one schedule run delivers; the rest wait for the next run.
WEBHOOK_EVENTS_PER_RUN = 500
# A run starts no new POST after this long, so slow receivers do not take it
# past DELIVERY_TIME_LIMIT.
DELIVERY_SEND_SECONDS = 90


@temporal_activity(time_limit=EVALUATOR_TIME_LIMIT, queue="default", max_retries=0)
def evaluate_agentcc_email_alerts_activity():
    """One evaluator tick: threshold events, then every pending send."""
    from agentcc.services.alert_dispatcher import evaluate_email_alerts

    result = evaluate_email_alerts()
    logger.info("agentcc_email_alerts_evaluated", **result)
    return result


@temporal_activity(time_limit=EVALUATOR_TIME_LIMIT, queue="default", max_retries=0)
def dispatch_agentcc_email_alerts_activity(org_id):
    """Send one org's pending alert events now (started by log ingestion).

    Not retried by Temporal: a failed send stays pending and the evaluator
    schedule tries it again later (alert_dispatcher.FIRST_RETRY_WAIT).
    """
    from agentcc.services.alert_dispatcher import dispatch_pending

    result = dispatch_pending(org_id=org_id)
    logger.info("agentcc_email_alerts_dispatched", org_id=str(org_id), **result)
    return result


@temporal_activity(time_limit=DELIVERY_TIME_LIMIT, queue="default", max_retries=0)
def deliver_agentcc_webhook_events_activity():
    """Deliver the webhook events that are due (new, or past next_retry_at)."""
    from agentcc.services.webhook_delivery import (
        deliver_webhook_events,
        fail_stale_webhook_events,
    )

    too_old = fail_stale_webhook_events()
    sent = deliver_webhook_events(
        limit=WEBHOOK_EVENTS_PER_RUN, max_seconds=DELIVERY_SEND_SECONDS
    )
    return {**sent, "too_old": too_old}


@temporal_activity(time_limit=DELIVERY_TIME_LIMIT, queue="default", max_retries=0)
def deliver_agentcc_webhook_event_activity(event_id):
    """Deliver one webhook event now (the console's Retry)."""
    from agentcc.services.webhook_delivery import deliver_webhook_events

    return deliver_webhook_events(event_ids=[event_id], limit=1)


AGENTCC_ALERT_SCHEDULES: list[ScheduleConfig] = [
    ScheduleConfig(
        schedule_id="agentcc-alerts-evaluator",
        activity_name="evaluate_agentcc_email_alerts_activity",
        interval_seconds=60,
        queue="default",
        description=(
            "Evaluate gateway email alert thresholds (error rate, p95 latency, "
            "spend) and send pending alert emails (every minute)"
        ),
    ),
    ScheduleConfig(
        schedule_id="agentcc-webhook-delivery",
        activity_name="deliver_agentcc_webhook_events_activity",
        interval_seconds=30,
        queue="default",
        description=(
            "Deliver pending gateway webhook events whose retry is due, with "
            "backoff (every 30 s)"
        ),
    ),
]
