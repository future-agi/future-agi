"""Scheduled monthly refill task for Startup Plan & custom scoped credit grants."""

from __future__ import annotations

import structlog

logger = structlog.get_logger(__name__)


def run_monthly_scoped_credit_refills() -> dict:
    """Refill all due active scoped credit grants idempotently."""
    from ee.usage.services.scoped_credits import refill_due_monthly_scoped_credits

    result = refill_due_monthly_scoped_credits()
    logger.info(
        "scoped_credit_monthly_refill_batch",
        checked=result["checked"],
        refilled=result["refilled"],
        skipped=result["skipped"],
        errors=result["errors"],
    )
    return result


try:
    from tfc.celery import celery_app

    @celery_app.task(
        name="ee.usage.tasks.scoped_credits.refill_monthly_scoped_credits_task",
        bind=True,
        max_retries=0,
        time_limit=1800,
        acks_late=False,
        queue="celery",
    )
    def refill_monthly_scoped_credits_task(self) -> dict:
        """Celery beat entry point for monthly scoped credit refills."""
        return run_monthly_scoped_credit_refills()

except Exception:  # noqa: BLE001 - fallback when Celery is not configured

    def refill_monthly_scoped_credits_task() -> dict:
        """Fallback callable when Celery is unavailable."""
        return run_monthly_scoped_credit_refills()
