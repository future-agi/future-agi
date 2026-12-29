"""Expire parked hosted environment builds whose build question wait window elapsed."""

from __future__ import annotations

import structlog

from tfc.temporal.drop_in import temporal_activity

logger = structlog.get_logger(__name__)


@temporal_activity(time_limit=300, max_retries=0, queue="default")
def expire_parked_hosted_harness_builds() -> dict[str, int]:
    """Fail parked builds past their 7-day build_parked expiry as question_unanswered."""
    from simulate.services.harness_build_questions import expire_parked_builds

    expired = expire_parked_builds()
    if expired:
        logger.info("hosted_harness_parked_builds_expired", expired=expired)
    return {"expired": expired}
