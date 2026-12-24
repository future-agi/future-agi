"""A first sort that stopped without saying so.

Turning Topics on marks the project ``backfilling`` and starts the enable
workflow, which ends by marking it live, or off with the reason when the
start failed. When the workflow ends without either write (its fail step
could not reach a busy database, or the run hit its execution timeout), the
project would read "backfilling" forever with nothing sorting it, and the
setup page would offer no way to start again.

``start_stalled`` tells such a start apart: still ``backfilling``, started
long enough ago for its workflow to exist, and no enable workflow running
for the project. The setup read then shows it as the failed start it is
(reading writes nothing), and Turn on records it so (``settle_stalled_start``,
the state the workflow's fail step writes) and starts again. A retry
resumes: the topics already written are kept and the units already read are
left out of the next sort.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import structlog
from django.core.cache import cache
from django.utils import timezone

logger = structlog.get_logger(__name__)

# The workflow is started right after the config commits; a start younger
# than this may not have reached Temporal yet, so it is never called stalled.
STALL_GRACE = timedelta(minutes=2)
# Temporal is asked about one project at most this often.
CHECK_TTL_S = 20
# Why a stalled start reads as off: the paused reason the workflow's fail
# step keeps for any failure but the models refusing the install
# (``tfc.temporal.topics.enable.TURN_ON_FAILED``).
STALLED_REASON = "start_failed"


def _cache_key(project_id) -> str:
    return f"topics-enable-gone:{project_id}"


def _started_at(config) -> datetime | None:
    raw = (config.backfill_progress or {}).get("started_at")
    if raw:
        try:
            value = datetime.fromisoformat(str(raw))
        except ValueError:
            value = None
        if value is not None:
            return value if value.tzinfo else value.replace(tzinfo=UTC)
    return getattr(config, "updated_at", None)


def _describe_gone(project_id) -> bool:
    """Whether no enable workflow is running for the project: never started,
    gone from retention, or closed (completed, failed, timed out). Any other
    RPC failure propagates: an unreachable Temporal is not an answer."""
    from temporalio.client import WorkflowExecutionStatus
    from temporalio.service import RPCError, RPCStatusCode

    from tfc.temporal.common.client import get_client
    from tfc.temporal.topics.starters import _run, enable_id

    async def describe() -> bool:
        client = await get_client()
        handle = client.get_workflow_handle(enable_id(project_id))
        try:
            description = await handle.describe()
        except RPCError as exc:
            if exc.status == RPCStatusCode.NOT_FOUND:
                return True
            raise
        return description.status != WorkflowExecutionStatus.RUNNING

    return bool(_run(describe))


def enable_workflow_gone(project_id) -> bool:
    """``_describe_gone``, asked at most every ``CHECK_TTL_S`` per project.
    False when Temporal cannot be asked: the start is then taken to be
    running, never settled blind."""
    key = _cache_key(project_id)
    known = cache.get(key)
    if known is not None:
        return bool(known)
    try:
        gone = _describe_gone(project_id)
    except Exception:  # noqa: BLE001 - a call into Temporal; fails closed below
        logger.warning(
            "topics_enable_describe_failed",
            project_id=str(project_id),
            exc_info=True,
        )
        gone = False
    cache.set(key, gone, CHECK_TTL_S)
    return gone


def start_stalled(config, *, now: datetime | None = None) -> bool:
    """Whether ``config`` is a first sort that stopped without saying so."""
    from tracer.models.topics import TopicConfigStatus

    if config is None or config.pk is None:
        return False
    if config.status != TopicConfigStatus.BACKFILLING:
        return False
    started = _started_at(config)
    if started is not None and (now or timezone.now()) - started < STALL_GRACE:
        return False
    return enable_workflow_gone(config.project_id)


def settle_stalled_start(config) -> bool:
    """Record a stalled first sort as a failed start (Topics off, saying it
    could not start), as the workflow's fail step would have. True when it
    did; ``config`` is then read again."""
    if not start_stalled(config):
        return False
    from tfc.temporal.topics.enable import run_fail

    run_fail({"project_id": str(config.project_id), "lens": None, "reason": ""})
    cache.delete(_cache_key(config.project_id))
    logger.warning(
        "topics_enable_stalled_start_settled", project_id=str(config.project_id)
    )
    config.refresh_from_db()
    return True
