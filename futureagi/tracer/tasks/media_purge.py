"""Purge a PII-redacting project's offloaded media (tracer.utils.media_offload)."""

from tfc.temporal import temporal_activity

# Leave the rest of the time limit for the run to finish and enqueue its successor.
PURGE_TIME_BUDGET_SECONDS = 1500


@temporal_activity(
    name="tracer.media.purge_project_media",
    queue="tasks_s",
    time_limit=1800,
    max_retries=5,
    retry_delay=60,
)
def purge_observe_media(project_id: str) -> dict:
    """Idempotent and resumable: a failed object removal leaves its row live and
    fails the run, so the retry picks up exactly what is left. A run that spends
    its time budget with rows left enqueues the purge again."""
    from tracer.utils.media_offload import purge_project_media

    result = purge_project_media(
        project_id, time_budget_seconds=PURGE_TIME_BUDGET_SECONDS
    )
    if result["failed"]:
        raise RuntimeError(f"{result['failed']} media objects could not be removed")
    if result.get("more"):
        purge_observe_media.delay(project_id)
    return result


@temporal_activity(
    name="tracer.media.sweep_media_prefix",
    queue="tasks_s",
    time_limit=1800,
    max_retries=5,
    retry_delay=300,
)
def sweep_observe_media_prefix(prefix: str) -> dict:
    """Retry the removal a hard delete or a soft delete could not finish: remove
    what is stored under one project's key prefix and no live row uses. A failed
    removal raises so the activity is retried."""
    from tracer.utils.media_offload import sweep_media_prefix

    result = sweep_media_prefix(prefix)
    if result["failed"]:
        raise RuntimeError(f"{result['failed']} media objects could not be removed")
    if result.get("skipped"):
        # Too young to tell from an upload in flight: look again after the retry
        # delay (the row has committed by then, or the object is old enough).
        raise RuntimeError(f"{result['skipped']} media objects are still too young")
    return result
