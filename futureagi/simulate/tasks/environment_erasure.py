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
    include_org_prefixes: bool = True,
    test_execution_ids: list[str] | None = None,
    prefix_cursor: int = 0,
    batch_size: int = DEFAULT_BATCH_SIZE,
    max_batches: int = DEFAULT_MAX_BATCHES,
) -> dict[str, int | bool | None]:
    """Purge one bounded window of environment objects and re-enqueue if more remain."""
    exec_ids = list(test_execution_ids or ())
    result = purge_organization_environment_storage(
        organization_id,
        include_org_prefixes=include_org_prefixes,
        test_execution_ids=exec_ids,
        prefix_cursor=prefix_cursor,
        batch_size=batch_size,
        max_batches=max_batches,
    )
    if result["has_more"]:
        next_cursor = result["next_prefix_cursor"]
        requeue_kwargs: dict[str, object] = {
            "include_org_prefixes": include_org_prefixes,
            "prefix_cursor": next_cursor if isinstance(next_cursor, int) else 0,
            "batch_size": batch_size,
            "max_batches": max_batches,
        }
        if exec_ids:
            requeue_kwargs["test_execution_ids"] = exec_ids
        purge_organization_environment_storage_task.delay(
            organization_id, **requeue_kwargs
        )
        logger.info(
            "simulate_environment_storage_erasure_requeued organization_id=%s removed=%s next_prefix_cursor=%s",
            organization_id,
            result["removed"],
            next_cursor,
        )
    return result
