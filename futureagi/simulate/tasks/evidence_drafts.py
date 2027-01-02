from __future__ import annotations

from django.db import close_old_connections

from tfc.temporal.drop_in import temporal_activity

__all__ = [
    "continue_evidence_drafting",
    "forget_evidence_drafting",
    "schedule_next_batch",
    "sweep_stale_evidence_drafts",
]


@temporal_activity(time_limit=300, max_retries=3, queue="default")
def forget_evidence_drafting(
    evidence_import_id: str, drafting_job_id: str | None = None
) -> str:
    """Delete a settled evidence drafting chat: its sandbox, checkpoints, rows."""
    from simulate.services.evidence_drafts import forget

    if drafting_job_id is None:
        # An activity queued before job IDs were included cannot tell which job
        # it should remove. The sweep will find any settled job still waiting.
        return "deferred"
    close_old_connections()
    try:
        forget(evidence_import_id, drafting_job_id)
        return "forgotten"
    finally:
        close_old_connections()


# No retry: the next pass picks up whatever this one could not finish.
@temporal_activity(time_limit=300, max_retries=0, queue="default")
def sweep_stale_evidence_drafts() -> dict[str, int]:
    """Settle drafting chats that never finished, and finish any deletion that
    stopped part way, so no customer text outlives its import in a hidden job."""
    from simulate.services.chat_sandbox_cleanup import retry_pending_sandbox_stops
    from simulate.services.evidence_drafts import sweep

    close_old_connections()
    try:
        counts = sweep()
        retry_pending_sandbox_stops()
        return counts
    finally:
        close_old_connections()


def schedule_forget(evidence_import_id: str, drafting_job_id: str):
    from temporalio.common import WorkflowIDConflictPolicy

    return forget_evidence_drafting.apply_async(
        args=[evidence_import_id, drafting_job_id],
        task_id=f"evidence-forget-{drafting_job_id}",
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )


# No retry: the periodic sweep recovers any stalled import if this run fails.
@temporal_activity(time_limit=300, max_retries=0, queue="default")
def continue_evidence_drafting(evidence_import_id: str) -> str:
    """Continue drafting queued batches for a single evidence import."""
    from simulate.services.evidence_drafts import start_next_batch

    close_old_connections()
    try:
        started = start_next_batch(evidence_import_id)
        return "started" if started is not None else "idle"
    finally:
        close_old_connections()


def schedule_next_batch(evidence_import_id: str):
    from temporalio.common import WorkflowIDConflictPolicy

    return continue_evidence_drafting.apply_async(
        args=[evidence_import_id],
        task_id=f"evidence-next-batch-{evidence_import_id}",
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )
