"""Usage event emitter — the ONLY way to record usage.

Usage:
    from ee.usage.schemas.event_types import BillingEventType
    from ee.usage.schemas.events import UsageEvent
    from ee.usage.services.emitter import emit

    emit(UsageEvent(org_id="org-123", event_type=BillingEventType.TURING_LARGE_EVALUATOR))

Fire-and-forget. Non-blocking (~0.5ms). On Redis failure, logs but does NOT raise.
An event that was given its event_id is kept and sent again (unsent_usage.py).
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Iterable
from typing import Optional

import redis
import structlog
from django.conf import settings
from ee.usage.schemas.events import UsageEvent
from ee.usage.services.unsent_usage import Unsent, UnsentUsage
from tfc.logging.sentry import capture_message

logger = structlog.get_logger(__name__)

STREAM_KEY = "usage:events"

_redis_client: Optional[redis.Redis] = None
_resend_client: Optional[redis.Redis] = None
_consumer_started: bool = False
_unsent = UnsentUsage.of_this_process()
RESEND_TIMEOUT_SECONDS = 5


def get_redis() -> redis.Redis:
    """Get or create the Redis client singleton."""
    global _redis_client
    if _redis_client is None:
        redis_url = getattr(settings, "REDIS_URL", "redis://localhost:6379/0")
        _redis_client = redis.Redis.from_url(redis_url, decode_responses=True)
    return _redis_client


def _get_resend_redis() -> redis.Redis:
    """The client of the queue. It gives up on a connection that stays silent: the
    queue has one thread, and an entry sent twice keeps its event_id."""
    global _resend_client
    if _resend_client is None:
        _resend_client = redis.Redis.from_url(
            settings.REDIS_URL,
            decode_responses=True,
            socket_connect_timeout=RESEND_TIMEOUT_SECONDS,
            socket_timeout=RESEND_TIMEOUT_SECONDS,
        )
    return _resend_client


def _send_again(event: UsageEvent) -> None:
    _get_resend_redis().xadd(
        STREAM_KEY, _stream_fields(event), maxlen=settings.USAGE_EVENTS_MAX_LEN
    )


def _stream_fields(event: UsageEvent) -> dict[str, str]:
    """The event as the flat text fields of a stream entry. The consumer reads
    the details, such as the workspace, from ``properties`` only."""
    fields = {}
    for key, value in event.model_dump(mode="json").items():
        if isinstance(value, dict):
            fields[key] = json.dumps(value)
        elif value is not None:
            fields[key] = str(value)
    return fields


def emit(event: UsageEvent) -> None:
    """Emit a usage event to the Redis Stream.

    This is the ONLY way to record usage in the system.
    Non-blocking, fire-and-forget. ~0.5ms.

    On Redis failure: logs the error, does NOT raise.
    The user's action must not fail because metering failed.

    An event that was given its ``event_id`` is kept in this process and sent when
    Redis is back: work that runs again reports it again under the same id, which
    the consumer counts once. An event without one gets a new id each time, so
    keeping it could charge the same work more than once. It is lost.

    A no-op unless settings.USAGE_EVENTS_ENABLED: without the consumer that
    drains the stream, it would only grow until Redis is full.
    """
    if not settings.USAGE_EVENTS_ENABLED:
        return

    # Lazy-start the consumer workflow on first emit (singleton, non-blocking)
    global _consumer_started
    if not _consumer_started:
        try:
            from ee.cloud.temporal.workflows import UsageConsumerWorkflow
            from temporalio.common import WorkflowIDConflictPolicy
            from tfc.temporal.common.client import (
                _run_async_in_sync_context,
                get_client_sync,
            )

            client = get_client_sync()
            _run_async_in_sync_context(
                lambda: client.start_workflow(
                    UsageConsumerWorkflow.run,
                    None,  # No initial state — workflow uses defaults
                    id="usage-consumer-singleton",
                    task_queue="default",
                    id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
                )
            )
            _consumer_started = True
        except Exception:
            logger.debug("usage_consumer_start_deferred")

    try:
        get_redis().xadd(
            STREAM_KEY, _stream_fields(event), maxlen=settings.USAGE_EVENTS_MAX_LEN
        )
    except Exception as error:
        # Every error of Redis can pass (away, loading, read-only, full), so the
        # event waits for it. Any other error would come again.
        kept = (
            isinstance(error, (redis.RedisError, OSError))
            and "event_id" in event.model_fields_set
            and _unsent.keep(
                Unsent(
                    event.org_id,
                    event.event_type,
                    event.amount,
                    lambda: _send_again(event),
                )
            )
        )
        _report_unsent(
            logger.exception, event.org_id, event.event_type, event.amount, kept
        )


def emit_later(
    events: Callable[[], Iterable[UsageEvent]],
    *,
    org_id: str,
    event_type: str,
    amount: float,
) -> None:
    """Report usage that cannot be told before Redis answers again.

    ``events`` is asked for the events then, and again after each error, so it has
    to give the same ones each time. ``amount`` is what is lost if that never comes.
    """
    if not settings.USAGE_EVENTS_ENABLED:
        return

    def send() -> None:
        for event in events():
            _send_again(event)

    kept = _unsent.keep(Unsent(org_id, event_type, amount, send))
    _report_unsent(logger.error, org_id, event_type, amount, kept)


def close_unsent_usage() -> None:
    """The process ends: send what waits, or report it as lost. For processes that
    end without running their exit handlers."""
    _unsent.close()


def _report_unsent(
    log: Callable[..., object],
    org_id: str,
    event_type: str,
    amount: float,
    kept: bool,
) -> None:
    """Log and raise the alarm for usage that Redis did not take.

    Fire-and-forget billing: usage that is not kept is permanently lost, and kept
    usage is lost if the process ends first; otherwise invisible. The structured
    log already reaches Sentry via the logging integration, but stack-grouped —
    add an explicit, stable capture tagged ``emit_failed_total`` so lost billing
    is a first-class alert target. Sentry is HTTP, so it fires even when a Redis
    outage is the cause; capture_message no-ops when Sentry is off and never raises.
    """
    log(
        "usage_event_emit_failed",
        event_type=event_type,
        org_id=org_id,
        amount=amount,
        kept=kept,
    )
    capture_message(
        "usage_event_emit_failed",
        level="error",
        tags={"alarm": "emit_failed_total", "event_type": str(event_type)},
        context={"billing": {"org_id": org_id, "amount": amount, "kept": kept}},
    )


_DEFAULT_EMIT = emit


def emit_with_ack(event: UsageEvent) -> bool:
    """Emit a usage event and return True iff it was written to the Redis Stream."""
    current_emit = sys.modules[__name__].__dict__.get("emit")
    if callable(current_emit) and current_emit is not _DEFAULT_EMIT:
        res: object = current_emit(event)
        return res is not False
    if not settings.USAGE_EVENTS_ENABLED:
        return False

    try:
        data = {
            "event_id": event.event_id,
            "org_id": event.org_id,
            "event_type": event.event_type,
            "amount": str(event.amount),
            "timestamp": event.timestamp.isoformat(),
        }
        workspace_id = getattr(event, "workspace_id", None)
        if workspace_id:
            data["workspace_id"] = str(workspace_id)
        for key, value in event.properties.items():
            if value is not None:
                data[key] = str(value)

        get_redis().xadd(STREAM_KEY, data, maxlen=settings.USAGE_EVENTS_MAX_LEN)
        return True
    except (redis.RedisError, OSError, RuntimeError, ValueError, TypeError):
        logger.error(
            "usage_emit_failed",
            org_id=event.org_id,
            event_type=event.event_type,
            amount=event.amount,
            exc_info=True,
        )
        capture_message(
            "usage_emit_failed: billing event dropped",
            level="error",
            tags={"alarm": "emit_failed_total", "event_type": str(event.event_type)},
            context={"billing": {"org_id": event.org_id, "amount": event.amount}},
        )
        return False
