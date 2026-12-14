"""Sweep simulation and optimizer runs stranded by worker or database loss.

Long-running workflows finalize their DB rows in ordinary execution, including
in error handlers. When a worker dies mid-run or a database outage interrupts
finalization, the workflow closes without updating the database and the row
stays PENDING or RUNNING indefinitely. This sweep detects runs whose backing
workflow is gone (or whose hard runtime ceiling has elapsed) and transitions
them atomically to FAILED with a truthful reason.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import structlog

logger = structlog.get_logger(__name__)

# Newly created runs get time for their Temporal workflow to start before sweep.
START_GRACE = timedelta(minutes=5)
# Exceeds the 4h run_optimization_activity timeout plus setup/finalize grace.
PROMPT_OPTIMISER_MAX_RUNTIME = timedelta(hours=5)
# Exceeds execute_optimiser_run's 3600s time limit (max_retries=0) plus grace.
AGENT_OPTIMISER_STALE_AFTER = timedelta(minutes=75)
# Hard ceiling for executor-driven test executions whose workflow hung.
TEST_EXECUTION_MAX_RUNTIME = timedelta(hours=12)

_BATCH_LIMIT = 100

REASON_PROMPT_OPT_NOT_SCHEDULED = (
    "Optimization run could not be scheduled; start it again."
)
REASON_PROMPT_OPT_WORKER_LOST = (
    "Optimization worker stopped before completing this run."
)
REASON_PROMPT_OPT_TIMEOUT = "Optimization run exceeded its maximum runtime."
REASON_AGENT_OPT_STALE = "Agent analyser worker stopped before completing this run."
REASON_TEST_EXEC_NOT_SCHEDULED = (
    "Simulation run could not be scheduled; start it again."
)
REASON_TEST_EXEC_WORKER_LOST = "Simulation worker stopped before completing this run."
REASON_TEST_EXEC_TIMEOUT = "Simulation run exceeded its maximum runtime."


def _now(now: datetime | None) -> datetime:
    if now is not None:
        return now
    from django.utils import timezone

    return timezone.now()


def _prompt_optimiser_run_model():
    from simulate.models.agent_prompt_optimiser_run import AgentPromptOptimiserRun

    return AgentPromptOptimiserRun


def _agent_optimiser_run_model():
    from simulate.models.agent_optimiser_run import AgentOptimiserRun

    return AgentOptimiserRun


def _test_execution_model():
    from simulate.models.test_execution import TestExecution

    return TestExecution


def agent_prompt_optimiser_workflow_running(run_id: str) -> bool:
    import tfc.temporal.agent_prompt_optimiser.client as client_module

    _check = getattr(client_module, "agent_prompt_optimiser_workflow_running", None)
    if _check is None:
        return False
    return bool(_check(run_id))


def test_execution_workflow_running(test_execution_id: str) -> bool:
    import simulate.temporal.client as client_module

    _check = getattr(client_module, "test_execution_workflow_running", None)
    if _check is None:
        return False
    return bool(_check(test_execution_id))


def sweep_stranded_prompt_optimiser_runs(
    now: datetime | None = None,
) -> dict[str, int]:
    """Fail active AgentPromptOptimiserRun rows whose workflow is gone or overdue."""
    current = _now(now)
    model = _prompt_optimiser_run_model()
    active_statuses = [model.Status.PENDING, model.Status.RUNNING]
    runs = model.no_workspace_objects.filter(
        status__in=active_statuses,
        created_at__lte=current - START_GRACE,
    ).order_by("created_at")[:_BATCH_LIMIT]

    counts = {"checked": 0, "failed": 0, "errors": 0}
    for run in runs:
        counts["checked"] += 1
        try:
            overdue = (current - run.created_at) >= PROMPT_OPTIMISER_MAX_RUNTIME
            if overdue:
                reason = REASON_PROMPT_OPT_TIMEOUT
            else:
                if agent_prompt_optimiser_workflow_running(str(run.id)):
                    continue
                reason = (
                    REASON_PROMPT_OPT_NOT_SCHEDULED
                    if run.status == model.Status.PENDING
                    else REASON_PROMPT_OPT_WORKER_LOST
                )
            updated = model.no_workspace_objects.filter(
                id=run.id,
                status__in=active_statuses,
            ).update(
                status=model.Status.FAILED,
                error_message=reason,
                updated_at=current,
            )
            if updated:
                counts["failed"] += 1
                logger.warning(
                    "prompt_optimiser_run_swept",
                    run_id=str(run.id),
                    previous_status=run.status,
                    reason=reason,
                )
        except Exception:
            counts["errors"] += 1
            logger.exception(
                "prompt_optimiser_run_sweep_failed",
                run_id=str(run.id),
            )
    return counts


def sweep_stranded_agent_optimiser_runs(
    now: datetime | None = None,
) -> dict[str, int]:
    """Fail stale AgentOptimiserRun rows left active after worker or DB loss."""
    current = _now(now)
    model = _agent_optimiser_run_model()
    active_statuses = [
        model.OptimiserStatus.PENDING,
        model.OptimiserStatus.RUNNING,
    ]
    runs = model.no_workspace_objects.filter(
        status__in=active_statuses,
        updated_at__lte=current - AGENT_OPTIMISER_STALE_AFTER,
    ).order_by("created_at")[:_BATCH_LIMIT]

    counts = {"checked": 0, "failed": 0, "errors": 0}
    for run in runs:
        counts["checked"] += 1
        try:
            metadata = dict(run.metadata) if isinstance(run.metadata, dict) else {}
            metadata["error"] = REASON_AGENT_OPT_STALE
            updated = model.no_workspace_objects.filter(
                id=run.id,
                status__in=active_statuses,
            ).update(
                status=model.OptimiserStatus.FAILED,
                metadata=metadata,
                updated_at=current,
            )
            if updated:
                counts["failed"] += 1
                logger.warning(
                    "agent_optimiser_run_swept",
                    run_id=str(run.id),
                    previous_status=run.status,
                    reason=REASON_AGENT_OPT_STALE,
                )
        except Exception:
            counts["errors"] += 1
            logger.exception(
                "agent_optimiser_run_sweep_failed",
                run_id=str(run.id),
            )
    return counts


def sweep_stranded_test_executions(
    now: datetime | None = None,
) -> dict[str, int]:
    """Fail executor-driven TestExecution rows whose Temporal workflow vanished."""
    current = _now(now)
    model = _test_execution_model()
    active_statuses = [
        model.ExecutionStatus.PENDING,
        model.ExecutionStatus.RUNNING,
    ]
    executions = model.no_workspace_objects.filter(
        status__in=active_statuses,
        picked_up_by_executor=True,
        created_at__lte=current - START_GRACE,
    ).order_by("created_at")[:_BATCH_LIMIT]

    counts = {"checked": 0, "failed": 0, "errors": 0}
    for execution in executions:
        counts["checked"] += 1
        try:
            overdue = (current - execution.created_at) >= TEST_EXECUTION_MAX_RUNTIME
            if overdue:
                reason = REASON_TEST_EXEC_TIMEOUT
            else:
                if test_execution_workflow_running(str(execution.id)):
                    continue
                reason = (
                    REASON_TEST_EXEC_NOT_SCHEDULED
                    if execution.status == model.ExecutionStatus.PENDING
                    else REASON_TEST_EXEC_WORKER_LOST
                )
            updated = model.no_workspace_objects.filter(
                id=execution.id,
                status__in=active_statuses,
            ).update(
                status=model.ExecutionStatus.FAILED,
                error_reason=reason,
                completed_at=current,
                updated_at=current,
            )
            if updated:
                counts["failed"] += 1
                logger.warning(
                    "test_execution_run_swept",
                    test_execution_id=str(execution.id),
                    previous_status=execution.status,
                    reason=reason,
                )
        except Exception:
            counts["errors"] += 1
            logger.exception(
                "test_execution_sweep_failed",
                test_execution_id=str(execution.id),
            )
    return counts


def sweep_stranded_runs(now: datetime | None = None) -> dict[str, dict[str, int]]:
    """Run all stranded-run sweeps with per-category failure isolation."""
    current = _now(now)
    results: dict[str, dict[str, int]] = {}
    for key, sweeper in (
        ("prompt_optimiser", sweep_stranded_prompt_optimiser_runs),
        ("agent_optimiser", sweep_stranded_agent_optimiser_runs),
        ("test_executions", sweep_stranded_test_executions),
    ):
        try:
            results[key] = sweeper(now=current)
        except Exception:
            logger.exception("stranded_runs_sweep_category_failed", category=key)
            results[key] = {"checked": 0, "failed": 0, "errors": 1}
    return results
