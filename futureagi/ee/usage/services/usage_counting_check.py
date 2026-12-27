"""Look whether usage is being counted, start the job again when it has ended, and
raise the alarm when usage waits.

One job (``UsageConsumerWorkflow``) counts the usage of every organization. While it
stands still, no charge, budget, limit or warning moves, and the pages show the old
figures without a word. It is started by a process that starts or sends its first
usage, so on a running system nothing else brings it back.

The schedule ``usage-counting-check`` runs this on another queue than the job, so that
a worker of the job that hangs does not hold up the check as well. With
``AUTO_START_BILLING_CONSUMER=false`` it starts nothing and still raises the alarm; to
stop the job for a while and in silence, pause the schedule.
"""

from __future__ import annotations

import redis
import structlog
from django.conf import settings

from ee.usage.services.consumer_startup import (
    USAGE_CONSUMER_WORKFLOW_ID,
    _load_usage_consumer_workflow,
    ensure_usage_consumer_started_sync,
)
from ee.usage.services.emitter import STREAM_KEY, get_redis
from tfc.logging.sentry import capture_message
from tfc.temporal.common.client import get_workflow_status_sync

logger = structlog.get_logger(__name__)

# Usage is read within half a minute. A worker that dies with records in its hands, as
# at a release, holds them for about two minutes: that is no alarm.
WAIT_ALERT_S = 300
# The same alarm comes once in this time, for as long as it holds.
ALARM_TTL_S = 900
STATUS_TIMEOUT_S = 20


def check_usage_counting() -> dict[str, object]:
    """One look. Skipped where usage is not counted: OSS, or usage events switched off."""
    if not settings.USAGE_EVENTS_ENABLED or _load_usage_consumer_workflow() is None:
        return {"checked": False}
    job = _keep_job_running()
    return {"checked": True, "job": job, "waiting_seconds": _look_at_the_stream(job)}


def _keep_job_running() -> str:
    """The state in which the job was found. It never ends by itself, so an ended one
    is started again and reported."""
    found = get_workflow_status_sync(
        USAGE_CONSUMER_WORKFLOW_ID, timeout_seconds=STATUS_TIMEOUT_S
    )
    state = str(found["status_name"]) if found else "NOT_FOUND"
    if state == "RUNNING":
        return state
    started = ensure_usage_consumer_started_sync()
    if found:
        _alarm("usage_counting_job_had_ended", job=state, started_again=started)
    return state


def _look_at_the_stream(job: str) -> int:
    """How long the oldest record waits that is not counted, in seconds."""
    from ee.cloud.billing.consumer import CONSUMER_GROUP

    client = get_redis()
    try:
        groups = client.xinfo_groups(STREAM_KEY)
    except redis.ResponseError:
        return 0  # no usage yet: the stream does not exist
    group = next((g for g in groups if g["name"] == CONSUMER_GROUP), None)
    after = f"({group['last-delivered-id']}" if group else "-"
    oldest = [entry_id for entry_id, _ in client.xrange(STREAM_KEY, min=after, count=1)]
    # Read by the job, and not confirmed as counted.
    taken = client.xpending(STREAM_KEY, CONSUMER_GROUP) if group else {"pending": 0}
    if taken["pending"]:
        oldest.append(taken["min"])
    if not oldest:
        return 0
    now, _ = client.time()
    waiting: int = max(0, now - min(int(i.partition("-")[0]) for i in oldest) // 1000)
    if waiting > WAIT_ALERT_S:
        _alarm(
            "usage_counting_behind",
            job=job,
            waiting_seconds=waiting,
            taken=taken["pending"],
            not_read=group.get("lag") if group else client.xlen(STREAM_KEY),
        )
    return waiting


def _alarm(name: str, **details: object) -> None:
    """An error line for the log and, once in a while, an alert in Sentry."""
    logger.error(name, **details)
    try:
        due = get_redis().set(f"usage:alarm:{name}", "1", nx=True, ex=ALARM_TTL_S)
    except redis.RedisError:
        due = True  # an unreadable Redis must not hide an alarm
    if due:
        capture_message(
            name, level="error", tags={"alarm": name}, context={"billing": details}
        )
