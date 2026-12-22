"""Schedules and activities for gateway email alerts (R7-ALERTS).

- ``agentcc-alerts-evaluator`` (every minute): evaluates error.rate_spike,
  latency.spike and cost.threshold from each org's request logs and sends every
  alert's pending events, including the ones a cooldown, a provider failure or a
  failed Temporal start left behind (agentcc.services.alert_dispatcher).

``dispatch_agentcc_email_alerts_activity`` is started on demand, off the request
thread, by log ingestion after it records a request-level event.
"""

import structlog

from tfc.temporal.drop_in import temporal_activity
from tfc.temporal.schedules.config import ScheduleConfig

logger = structlog.get_logger(__name__)

# While a run is going, its schedule starts no other one
# (ScheduleOverlapPolicy.SKIP). A run stops starting sends well before its
# limit: EVALUATOR_SEND_SECONDS in the dispatcher.
EVALUATOR_TIME_LIMIT = 120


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
]
