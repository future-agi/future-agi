"""Gateway API key secret rotation schedule (TH-14033).

Every 5 minutes, closes the grace periods that have run out: the stored hash of
the previous secret is cleared and a "grace period expired" audit entry is
written. The gateway rejects an expired previous secret on its own clock, so
this schedule never decides whether a secret works.
"""

import structlog

from tfc.temporal.drop_in import temporal_activity
from tfc.temporal.schedules.config import ScheduleConfig

logger = structlog.get_logger(__name__)


@temporal_activity(time_limit=300, queue="default")
def expire_agentcc_previous_key_secrets_activity():
    """Record each rotated key whose previous secret's grace period ended."""
    from agentcc.services.auth_bridge import expire_previous_secrets

    closed = expire_previous_secrets()
    logger.info("agentcc_previous_key_secrets_expired", closed=closed)
    return {"closed": closed}


AGENTCC_KEY_ROTATION_SCHEDULES: list[ScheduleConfig] = [
    ScheduleConfig(
        schedule_id="agentcc-key-secret-grace-expiry",
        activity_name="expire_agentcc_previous_key_secrets_activity",
        interval_seconds=300,
        catchup_window_seconds=3600,
        queue="default",
        description=(
            "Close gateway API key grace periods that ran out and audit each "
            "expiry (every 5 min)"
        ),
    ),
]
