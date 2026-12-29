"""
Temporal activities for eval result clustering.

Mirrors trace_scanner tasks — cluster failing eval results into
TraceErrorGroup rows with source="eval".
"""

from datetime import timedelta

import structlog
from django.db import close_old_connections
from django.utils import timezone

from tfc.temporal import temporal_activity

logger = structlog.get_logger(__name__)

# Backstop on the per-dispatch drain loop: at most this many batches
# (× _CLUSTER_BATCH_LIMIT rows) before yielding. Every clustered row leaves a
# junction row, so the fetchable set strictly shrinks and normal drains stop on
# an empty batch well before this — it only bounds a project whose backlog is
# genuinely larger than the loop can drain in one dispatch.
_MAX_DRAIN_BATCHES = 60

# Lookback window for the periodic safety-net sweep. Every dispatch goes
# through the per-project coalescing gate and a drained project is a no-op, so
# a 24-hour window safely covers transient failures and drain-cap exhaustion.
_SWEEP_LOOKBACK_HOURS = 24


def dispatch_eval_clustering(project_id) -> bool:
    """Dispatch a project's clustering drain, coalesced per project.

    The single place that knows the dispatch contract, because there are two
    trigger sites that must not drift: ``run_entry`` (every eval-task eval, both
    the historical and continuous workflows) and the span-eval wrapper in
    ``tracer.utils.eval`` (feedback-driven re-evals, which never reach
    ``run_entry``).

    A fixed ``eval-cluster-{project_id}`` workflow id + USE_EXISTING collapses a
    burst of triggers onto the single in-flight drain. Fail-open, but at WARNING
    — never DEBUG: a silently swallowed dispatch is exactly what hid the cutover
    regression, and a clustering hiccup must not fail an eval that already
    produced a result.
    """
    try:
        from temporalio.common import WorkflowIDConflictPolicy

        cluster_eval_results_task.apply_async(
            args=(str(project_id),),
            task_id=f"eval-cluster-{project_id}",
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        )
        return True
    except Exception:
        logger.warning(
            "eval_clustering_dispatch_failed",
            project_id=str(project_id),
            exc_info=True,
        )
        return False


@temporal_activity(time_limit=300, queue="tasks_s", max_retries=0)
def sweep_eval_clustering(
    lookback_hours: int = _SWEEP_LOOKBACK_HOURS,
) -> dict[str, int]:
    """Periodic safety-net sweep that dispatches coalesced clustering drains.

    Recovers projects left with unclustered failing eval results after a drain
    activity hard-failure, drain-cap exhaustion, or a missed trigger.

    Discovery keys on ``EvalTask.updated_at`` rather than scanning
    ``EvalLogger``, clears ``EvalTask.Meta.ordering`` before ``.distinct()`` so
    each project is dispatched at most once, and always routes through
    ``dispatch_eval_clustering`` (never calling ``cluster_eval_results``
    inline) so the sweep cannot race an in-flight drain.
    """
    from tracer.models.eval_task import EvalTask, EvalTaskStatus

    close_old_connections()

    since = timezone.now() - timedelta(hours=lookback_hours)
    project_ids = list(
        EvalTask.objects.filter(updated_at__gte=since)
        .exclude(status=EvalTaskStatus.DELETED)
        .order_by()
        .values_list("project_id", flat=True)
        .distinct()
    )

    dispatched = 0
    failed = 0
    for project_id in project_ids:
        if dispatch_eval_clustering(project_id):
            dispatched += 1
        else:
            failed += 1

    logger.info(
        "sweep_eval_clustering_completed",
        lookback_hours=lookback_hours,
        projects=len(project_ids),
        dispatched=dispatched,
        failed=failed,
    )
    return {
        "projects": len(project_ids),
        "dispatched": dispatched,
        "failed": failed,
    }


@temporal_activity(time_limit=3600, queue="agent_compass", max_retries=1)
def cluster_eval_results_task(project_id: str):
    """Drain a project's unclustered failing eval-task results.

    Triggered per failing eval-task eval by ``run_entry`` — both the historical
    and continuous eval-task workflows drain every entry through it, so this
    covers both. Coalesced per project via the fixed ``eval-cluster-{project_id}``
    id + USE_EXISTING at the call site, so a burst of triggers collapses onto one
    run. That coalescing is also why the loop drains until a batch comes back
    EMPTY rather than merely short: a trigger that arrives while this run is
    working is folded into it and dropped, so anything committed during the final
    batch would otherwise wait for the project's next failing eval — which, for a
    finished one-shot task, never comes. Re-fetching until empty picks those rows
    up in the same run.

    Terminating on an empty fetch is safe because every row that clusters leaves
    a junction row carrying its ``eval_logger_id`` and so drops out of the next
    fetch. A row whose clustering *throws* does not. One the database refuses is
    left out of the batches after it, so the rows behind it still get their turn;
    any other is caught by ``clustered == 0``, which stops the loop and surfaces
    the failing downstream dependency rather than letting it spin.
    """
    from tracer.utils.eval_clustering import cluster_eval_results

    close_old_connections()

    clustered = new_clusters = assigned = 0
    refused: set[str] = set()
    for _ in range(_MAX_DRAIN_BATCHES):
        summary = cluster_eval_results(project_id, skip=refused)
        clustered += summary.clustered
        new_clusters += summary.new_clusters
        assigned += summary.assigned
        refused.update(summary.refused)
        if summary.fetched == 0 or not (summary.clustered or summary.refused):
            break
    else:
        # Ran the whole backstop without the fetchable set emptying — the backlog
        # is bigger than one dispatch can drain. The next trigger continues it,
        # but a finished one-shot task may never produce one, so this must not
        # read like a clean drain in the logs.
        logger.error(
            "eval_clustering_drain_cap_exhausted",
            project_id=project_id,
            batches=_MAX_DRAIN_BATCHES,
            clustered=clustered,
        )

    logger.info(
        "cluster_eval_results_task_completed",
        project_id=project_id,
        clustered=clustered,
        new_clusters=new_clusters,
        assigned=assigned,
        refused=len(refused),
    )
    return {
        "clustered": clustered,
        "new_clusters": new_clusters,
        "assigned": assigned,
    }
