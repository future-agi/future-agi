"""Scheduled count of collector spans ingestion would link to an end user.

The schedule is created paused. With the flag off, the activity returns before
using any database, cache, ClickHouse client or PII engine. Before enabling a
region, check signer parity, size the gauge and verify alerts in staging for
``lease_lost``, ``state_write_failed``, ``step_a_failed`` and ``gauge_blind``.
The activity returns counts by project and reason, never identity values.
"""

import structlog
from django.conf import settings

from tfc.settings.runtime_setting_specs import (
    COLLECTOR_END_USER_ACTIVITY_TIME_LIMIT_SECONDS,
)
from tfc.temporal import temporal_activity

logger = structlog.get_logger(__name__)
ALARM_COUNTERS = ("lease_lost", "state_write_failed", "step_a_failed")


@temporal_activity(
    name="tracer.resolve_collector_end_users",
    queue="tasks_l",
    time_limit=COLLECTOR_END_USER_ACTIVITY_TIME_LIMIT_SECONDS,
    schedule_to_start_timeout=120,
    max_retries=0,
)
def resolve_collector_end_users(payload: dict | None = None) -> dict:
    """Run one scheduled count, ignoring the schedule's optional payload."""
    if not settings.TRACER_COLLECTOR_END_USER_RESOLVE_ENABLED:
        return {"skipped_flag_off": 1}

    from tracer.services.clickhouse.v2 import collector_end_users

    failure = None
    try:
        result = collector_end_users.run_pass()
    except collector_end_users.LeaseLost:
        result = {"lease_lost": 1}
    except collector_end_users.CollectorEndUserResolveError as exc:
        failure = str(exc)
    except Exception as exc:  # noqa: BLE001 - no exception text reaches Temporal
        failure = f"collector_end_user_pass_failed:{type(exc).__name__}"
    if failure is not None:
        raise collector_end_users.CollectorEndUserResolveError(failure) from None
    alarms = {name: result[name] for name in ALARM_COUNTERS if result.get(name)}
    if alarms:
        logger.warning("collector_end_user_alarm", **alarms)
    return result
