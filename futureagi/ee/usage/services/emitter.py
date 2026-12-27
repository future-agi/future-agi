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

import functools
import json
import sys
from collections.abc import Callable

import redis
import structlog
from django.conf import settings
from redis.backoff import NoBackoff
from redis.retry import Retry

from ee.usage.schemas.events import UsageEvent
from ee.usage.services.unsent_usage import Unsent, UnsentUsage
from tfc.logging.sentry import capture_message
from tfc.utils.request_redis import RequestRedis, answers_requests

logger = structlog.get_logger(__name__)

STREAM_KEY = "usage:events"

_redis_client: redis.Redis | None = None
_request_redis_client: redis.Redis | None = None
_consumer_started: bool = False
_unsent = UnsentUsage.of_this_process()
STREAM_TIMEOUT_SECONDS = 5


def get_redis() -> redis.Redis:
    """Get or create the unlimited Redis client singleton.

    Waits for Redis as before, so credit checks, spend-limit and pause-budget
    checks, quota enforcement, and background billing jobs never refuse or drop
    work during a brief silence.
    """
    global _redis_client
    if _redis_client is None:
        redis_url = getattr(settings, "REDIS_URL", "redis://localhost:6379/0")
        _redis_client = redis.Redis.from_url(redis_url, decode_responses=True)
    return _redis_client


def get_request_redis() -> redis.Redis:
    """Redis client for ordinary web-request look-ups, DB-backed caches, and
    fail-open rate limits.

    In a web process this uses ``RequestRedis`` (short timeout and brief pause)
    so a silent Redis cannot hold signed-in requests. Outside web processes it
    delegates to ``get_redis()``.
    """
    global _request_redis_client
    if not answers_requests():
        return get_redis()
    if _request_redis_client is None:
        redis_url = getattr(settings, "REDIS_URL", "redis://localhost:6379/0")
        _request_redis_client = RequestRedis.at(redis_url)
    return _request_redis_client


@functools.cache
def _get_stream_redis() -> redis.Redis:
    """The client that writes events. It gives up on a connection that stays silent
    and does not try again by itself: the caller must not hang, the queue has one
    thread, and an entry sent twice keeps its event_id."""
    return redis.Redis.from_url(
        settings.REDIS_URL,
        decode_responses=True,
        socket_connect_timeout=STREAM_TIMEOUT_SECONDS,
        socket_timeout=STREAM_TIMEOUT_SECONDS,
        retry=Retry(NoBackoff(), 0),
    )


def _send(event: UsageEvent) -> None:
    _get_stream_redis().xadd(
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
            from temporalio.common import WorkflowIDConflictPolicy

            from ee.cloud.temporal.workflows import UsageConsumerWorkflow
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

    usage = Unsent(event.org_id, event.event_type, event.amount, lambda: _send(event))
    with _unsent.first_try(usage):
        try:
            usage.send()
        except Exception as error:  # noqa: BLE001 - metering must not fail the action
            # Every error of Redis can pass (away, loading, read-only, full), so the
            # event waits for it. Any other error would come again.
            kept = (
                isinstance(error, redis.RedisError | OSError)
                and "event_id" in event.model_fields_set
                and _unsent.keep(usage)
            )
            _report_unsent(
                logger.exception, event.org_id, event.event_type, event.amount, kept
            )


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
    """Emit a usage event and return True iff it was written to the Redis Stream.

    False also when Redis does not answer in time. It may have taken the event, so
    the caller reports it again under the same id."""
    current_emit = sys.modules[__name__].__dict__.get("emit")
    if callable(current_emit) and current_emit is not _DEFAULT_EMIT:
        res: object = current_emit(event)
        return res is not False
    if not settings.USAGE_EVENTS_ENABLED:
        return False

    try:
        _send(event)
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
