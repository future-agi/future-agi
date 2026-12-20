"""Durable background task for purging erased-organization environment storage."""

from __future__ import annotations

import logging

from simulate.services.erasure import (
    DEFAULT_BATCH_SIZE,
    DEFAULT_MAX_BATCHES,
    purge_organization_environment_storage,
)
from tfc.temporal.drop_in import temporal_activity

logger = logging.getLogger(__name__)


@temporal_activity(time_limit=300, max_retries=5, queue="default")
def purge_organization_environment_storage_task(
    organization_id: str,
    *,
    test_execution_ids: list[str] | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    max_batches: int = DEFAULT_MAX_BATCHES,
) -> dict[str, int | bool]:
    """Purge one bounded window of environment objects and re-enqueue if more remain."""
    exec_ids = list(test_execution_ids or ())
    result = purge_organization_environment_storage(
        organization_id,
        test_execution_ids=exec_ids,
        batch_size=batch_size,
        max_batches=max_batches,
    )
    if result["has_more"]:
        purge_organization_environment_storage_task.delay(
            organization_id,
            test_execution_ids=exec_ids,
            batch_size=batch_size,
            max_batches=max_batches,
        )
        logger.info(
            "simulate_environment_storage_erasure_requeued organization_id=%s removed=%s",
            organization_id,
            result["removed"],
        )
    return result
