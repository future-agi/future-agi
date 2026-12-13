"""Usage event emitter — the ONLY way to record usage.

Usage:
    from ee.usage.schemas.event_types import BillingEventType
    from ee.usage.schemas.events import UsageEvent
    from ee.usage.services.emitter import emit

    emit(UsageEvent(org_id="org-123", event_type=BillingEventType.TURING_LARGE_EVALUATOR))

Fire-and-forget. Non-blocking (~0.5ms). On Redis failure, logs but does NOT raise.
"""

from __future__ import annotations

import redis
import structlog
from django.conf import settings

from ee.usage.schemas.events import UsageEvent
from tfc.logging.sentry import capture_message

logger = structlog.get_logger(__name__)

STREAM_KEY = "usage:events"

_redis_client: redis.Redis | None = None
_consumer_started: bool = False


def get_redis() -> redis.Redis:
    """Get or create the Redis client singleton."""
    global _redis_client
    if _redis_client is None:
        redis_url = getattr(settings, "REDIS_URL", "redis://localhost:6379/0")
        _redis_client = redis.Redis.from_url(redis_url, decode_responses=True)
    return _redis_client


def emit_checked(event: UsageEvent) -> bool:
    """Emit a usage event to the Redis Stream and report whether delivery succeeded.

    Non-blocking, fire-and-forget. ~0.5ms.

    On Redis failure: logs the error, does NOT raise, and returns False.
    The user's action must not fail because metering failed.

    A no-op returning False unless settings.USAGE_EVENTS_ENABLED: without the
    consumer that drains the stream, it would only grow until Redis is full.
    """
    if not settings.USAGE_EVENTS_ENABLED:
        return False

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

    try:
        # Serialize to flat string dict for Redis Stream
        data = {}
        dumped = event.model_dump(mode="json")
        for key, value in dumped.items():
            if isinstance(value, dict):
                import json

                data[key] = json.dumps(value)
            elif value is not None:
                data[key] = str(value)

        get_redis().xadd(STREAM_KEY, data, maxlen=settings.USAGE_EVENTS_MAX_LEN)
        return True
    except Exception:
        # Fire-and-forget billing: a failure here is permanently lost usage,
        # otherwise invisible. The structured log already reaches Sentry via the
        # logging integration, but stack-grouped — add an explicit, stable
        # capture tagged ``emit_failed_total`` so lost billing is a first-class
        # alert target. Sentry is HTTP, so it fires even when a Redis outage is
        # the cause; capture_message no-ops when Sentry is off and never raises.
        logger.exception(
            "usage_event_emit_failed",
            event_type=event.event_type,
            org_id=event.org_id,
            amount=event.amount,
        )
        capture_message(
            "usage_event_emit_failed",
            level="error",
            tags={"alarm": "emit_failed_total", "event_type": str(event.event_type)},
            context={"billing": {"org_id": event.org_id, "amount": event.amount}},
        )
        return False


def emit(event: UsageEvent) -> None:
    """Emit a usage event to the Redis Stream (fire-and-forget)."""
    emit_checked(event)


_DEFAULT_EMIT = emit
