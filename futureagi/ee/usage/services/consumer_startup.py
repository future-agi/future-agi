"""Automatic startup helper for the billing usage stream consumer.

Ensures ``UsageConsumerWorkflow`` (singleton ID ``usage-consumer-singleton`` on
the ``default`` Temporal task queue) is running whenever
``settings.USAGE_EVENTS_ENABLED`` is true and ``ee.cloud`` is installed, without
waiting for a lazy Python ``emit()`` call or a manual ``manage.py
start_usage_consumer`` invocation.

Safe to invoke on OSS / self-hosted builds and when ``USAGE_EVENTS_ENABLED`` is
false: exits cleanly as a no-op without raising.
"""

from __future__ import annotations

import os
import sys
import time
from typing import Any

import structlog
from django.conf import settings

logger = structlog.get_logger(__name__)

USAGE_CONSUMER_WORKFLOW_ID = "usage-consumer-singleton"
USAGE_CONSUMER_TASK_QUEUE = "default"
_FALSY = frozenset({"0", "false", "no", "off", "n"})


def is_auto_start_enabled(env: dict[str, str] | None = None) -> bool:
    """Return True unless ``AUTO_START_BILLING_CONSUMER`` is explicitly disabled."""
    source = os.environ if env is None else env
    raw = str(source.get("AUTO_START_BILLING_CONSUMER", "true")).strip().lower()
    return raw not in _FALSY


def _load_usage_consumer_workflow() -> Any | None:
    try:
        from ee.cloud.temporal.workflows import UsageConsumerWorkflow

        return UsageConsumerWorkflow
    except ImportError:
        return None


async def ensure_usage_consumer_started_async(
    client: Any | None = None,
    *,
    force: bool = False,
) -> bool:
    """Idempotently start ``UsageConsumerWorkflow`` using an async Temporal client.

    Returns True when the workflow start RPC succeeded (or attached to the
    existing singleton via ``WorkflowIDConflictPolicy.USE_EXISTING``), False
    when skipped (disabled / OSS / non-fatal error).
    """
    if not force:
        if not getattr(settings, "USAGE_EVENTS_ENABLED", False):
            return False
        if not is_auto_start_enabled():
            return False

    workflow_cls = _load_usage_consumer_workflow()
    if workflow_cls is None:
        logger.debug("billing_consumer_auto_start_skipped_no_cloud_module")
        return False

    try:
        from temporalio.common import WorkflowIDConflictPolicy

        if client is None:
            from tfc.temporal.common.client import get_client

            client = await get_client()

        await client.start_workflow(
            workflow_cls.run,
            None,
            id=USAGE_CONSUMER_WORKFLOW_ID,
            task_queue=USAGE_CONSUMER_TASK_QUEUE,
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        )
        logger.info(
            "billing_consumer_started",
            workflow_id=USAGE_CONSUMER_WORKFLOW_ID,
            task_queue=USAGE_CONSUMER_TASK_QUEUE,
        )
        return True
    except Exception as exc:  # noqa: BLE001 - Temporal RPC boundary; startup auto-start must not fail boot
        logger.warning(
            "billing_consumer_auto_start_deferred",
            workflow_id=USAGE_CONSUMER_WORKFLOW_ID,
            error_type=type(exc).__name__,
            error=str(exc),
        )
        return False


def ensure_usage_consumer_started_sync(*, force: bool = False) -> bool:
    """Synchronous wrapper for bootstrap/supervisord startup paths."""
    if not force:
        if not getattr(settings, "USAGE_EVENTS_ENABLED", False):
            return False
        if not is_auto_start_enabled():
            return False

    workflow_cls = _load_usage_consumer_workflow()
    if workflow_cls is None:
        logger.debug("billing_consumer_auto_start_skipped_no_cloud_module")
        return False

    try:
        from temporalio.common import WorkflowIDConflictPolicy

        from tfc.temporal.common.client import (
            _run_async_in_sync_context,
            get_client_sync,
        )

        client = get_client_sync()
        _run_async_in_sync_context(
            lambda: client.start_workflow(
                workflow_cls.run,
                None,
                id=USAGE_CONSUMER_WORKFLOW_ID,
                task_queue=USAGE_CONSUMER_TASK_QUEUE,
                id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            )
        )
        logger.info(
            "billing_consumer_started",
            workflow_id=USAGE_CONSUMER_WORKFLOW_ID,
            task_queue=USAGE_CONSUMER_TASK_QUEUE,
        )
        return True
    except Exception as exc:  # noqa: BLE001 - Temporal RPC boundary; startup auto-start must not fail boot
        logger.warning(
            "billing_consumer_auto_start_deferred",
            workflow_id=USAGE_CONSUMER_WORKFLOW_ID,
            error_type=type(exc).__name__,
            error=str(exc),
        )
        return False


def main() -> int:
    """CLI entrypoint for standalone supervisord / init hooks.

    Exits 0 cleanly when disabled or when ``ee.cloud`` is not installed so
    OSS containers never trip supervisord's fatal eventlistener.
    """
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
    import django

    django.setup()

    if (
        not getattr(settings, "USAGE_EVENTS_ENABLED", False)
        or not is_auto_start_enabled()
    ):
        return 0
    if _load_usage_consumer_workflow() is None:
        return 0

    max_attempts = max(1, int(os.environ.get("BILLING_CONSUMER_START_ATTEMPTS", "10")))
    delay_seconds = max(
        0.5, float(os.environ.get("BILLING_CONSUMER_START_RETRY_SECONDS", "3"))
    )
    for attempt in range(1, max_attempts + 1):
        if ensure_usage_consumer_started_sync():
            return 0
        if attempt < max_attempts:
            time.sleep(delay_seconds)
    logger.warning(
        "billing_consumer_auto_start_exhausted_retries",
        attempts=max_attempts,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
