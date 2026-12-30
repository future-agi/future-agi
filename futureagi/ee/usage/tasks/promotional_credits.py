"""Scheduled daily expiry task for promotional managed-credit grants."""

from __future__ import annotations

import os
from datetime import datetime

import structlog
from django.conf import settings

logger = structlog.get_logger(__name__)


def _is_expiry_enabled() -> bool:
    configured = getattr(settings, "PROMOTIONAL_CREDIT_EXPIRY_ENABLED", None)
    if configured is not None:
        return bool(configured)
    raw = os.getenv("PROMOTIONAL_CREDIT_EXPIRY_ENABLED", "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def run_promotional_credit_expiry(
    *, dry_run: bool = False, as_of: datetime | None = None
) -> dict:
    """Expire all due promotional managed-credit grants idempotently."""
    if not _is_expiry_enabled():
        logger.info("promotional_credit_expiry_disabled")
        return {
            "skipped": True,
            "reason": "disabled",
            "checked_orgs": 0,
            "orgs_with_expiry": 0,
            "expired_grants": 0,
            "expired_micros": 0,
            "errors": 0,
        }

    from ee.usage.services.managed_credits import expire_promotional_credits

    result = expire_promotional_credits(as_of=as_of, dry_run=dry_run)
    logger.info(
        "promotional_credit_expiry_batch",
        dry_run=dry_run,
        checked_orgs=result["checked_orgs"],
        orgs_with_expiry=result["orgs_with_expiry"],
        expired_grants=result["expired_grants"],
        expired_micros=result["expired_micros"],
        held_grants=result.get("held_grants", 0),
        errors=result["errors"],
    )
    return result


try:
    from tfc.celery import celery_app

    @celery_app.task(
        name="ee.usage.tasks.promotional_credits.expire_promotional_credits_task",
        bind=True,
        max_retries=0,
        time_limit=1800,
        acks_late=False,
        queue="celery",
    )
    def expire_promotional_credits_task(self) -> dict:
        """Celery beat entry point for daily promotional credit expiry."""
        return run_promotional_credit_expiry()

except Exception:  # noqa: BLE001 - fallback when Celery is not configured

    def expire_promotional_credits_task() -> dict:
        """Fallback callable when Celery is unavailable."""
        return run_promotional_credit_expiry()
