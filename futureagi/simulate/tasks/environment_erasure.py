"""Durable background task for purging erased-organization environment storage."""

from __future__ import annotations

import logging

from temporalio import activity

from simulate.services.erasure import (
    DEFAULT_BATCH_SIZE,
    DEFAULT_MAX_BATCHES,
    EnvironmentStoragePurgeError,
    purge_organization_environment_storage,
)
from tfc.temporal.drop_in import temporal_activity

logger = logging.getLogger(__name__)


def _requeue_remaining(
    organization_id: str,
    result: dict[str, int | bool | None],
    *,
    include_org_prefixes: bool,
    test_execution_ids: list[str],
    project_ids: list[str],
    call_ids: list[str],
    provider_call_ids: list[str],
    batch_size: int,
    max_batches: int,
) -> None:
    if not result.get("has_more"):
        return
    next_cursor = result.get("next_prefix_cursor")
    requeue_kwargs: dict[str, object] = {
        "include_org_prefixes": include_org_prefixes,
        "prefix_cursor": next_cursor if isinstance(next_cursor, int) else 0,
        "batch_size": batch_size,
        "max_batches": max_batches,
    }
    if test_execution_ids:
        requeue_kwargs["test_execution_ids"] = test_execution_ids
    if project_ids:
        requeue_kwargs["project_ids"] = project_ids
    if call_ids:
        requeue_kwargs["call_ids"] = call_ids
    if provider_call_ids:
        requeue_kwargs["provider_call_ids"] = provider_call_ids
    purge_organization_environment_storage_task.delay(organization_id, **requeue_kwargs)
    logger.info(
        "simulate_environment_storage_erasure_requeued organization_id=%s removed=%s next_prefix_cursor=%s",
        organization_id,
        result["removed"],
        next_cursor,
    )


@temporal_activity(time_limit=300, max_retries=5, queue="default")
def purge_organization_environment_storage_task(
    organization_id: str,
    *,
    include_org_prefixes: bool = True,
    test_execution_ids: list[str] | None = None,
    project_ids: list[str] | None = None,
    call_ids: list[str] | None = None,
    provider_call_ids: list[str] | None = None,
    prefix_cursor: int = 0,
    batch_size: int = DEFAULT_BATCH_SIZE,
    max_batches: int = DEFAULT_MAX_BATCHES,
) -> dict[str, int | bool | None]:
    """Purge one bounded window of environment objects and re-enqueue if more remain."""
    exec_ids = list(test_execution_ids or ())
    proj_ids = list(project_ids or ())
    rec_call_ids = list(call_ids or ())
    rec_provider_ids = list(provider_call_ids or ())
    try:
        result = purge_organization_environment_storage(
            organization_id,
            include_org_prefixes=include_org_prefixes,
            test_execution_ids=exec_ids,
            project_ids=proj_ids,
            call_ids=rec_call_ids,
            provider_call_ids=rec_provider_ids,
            prefix_cursor=prefix_cursor,
            batch_size=batch_size,
            max_batches=max_batches,
        )
    except EnvironmentStoragePurgeError as exc:
        is_first_attempt = not activity.in_activity() or activity.info().attempt <= 1
        if is_first_attempt:
            try:
                _requeue_remaining(
                    organization_id,
                    exc.result,
                    include_org_prefixes=include_org_prefixes,
                    test_execution_ids=exec_ids,
                    project_ids=proj_ids,
                    call_ids=rec_call_ids,
                    provider_call_ids=rec_provider_ids,
                    batch_size=batch_size,
                    max_batches=max_batches,
                )
            except Exception:  # noqa: BLE001 - preserve the storage error for task retry
                logger.exception(
                    "simulate_environment_storage_erasure_requeue_failed organization_id=%s",
                    organization_id,
                )
        raise
    _requeue_remaining(
        organization_id,
        result,
        include_org_prefixes=include_org_prefixes,
        test_execution_ids=exec_ids,
        project_ids=proj_ids,
        call_ids=rec_call_ids,
        provider_call_ids=rec_provider_ids,
        batch_size=batch_size,
        max_batches=max_batches,
    )
    return result
