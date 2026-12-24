"""Sweep simulation and optimizer runs stranded by worker or database loss.

Long-running workflows finalize their DB rows in ordinary execution, including
in error handlers. When a worker dies mid-run or a database outage interrupts
finalization, the workflow closes without updating the database and the row
stays PENDING or RUNNING indefinitely. This sweep detects runs whose backing
workflow is gone and transitions them atomically to FAILED with a truthful
reason. A simulation or prompt-optimizer run whose workflow is still running is
left alone however old it is: a large run, or one queued behind a concurrency
limit, may need days, and its calls keep going whatever the row says.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

# Newly created runs get time for their Temporal workflow to start before sweep.
START_GRACE = timedelta(minutes=5)
# Exceeds EVAL_ONLY_CLAIM_TTL_SECONDS (300s) before treating legacy reservations as stale.
ORPHAN_RESERVATION_GRACE = timedelta(minutes=5)
# Exceeds execute_optimiser_run's 3600s time limit (max_retries=0) plus grace.
AGENT_OPTIMISER_STALE_AFTER = timedelta(minutes=75)
# Grace window before settling an active CallExecution whose parent run is terminal.
CALL_EXECUTION_STALE_GRACE = timedelta(minutes=15)
# Hard ceiling for a call stuck in an active status with no live workflow.
CALL_EXECUTION_MAX_RUNTIME = timedelta(hours=1)

_BATCH_LIMIT = 100
# Most pages of _BATCH_LIMIT runs one pass over the open runs reads.
_MAX_PAGES = 20

REASON_PROMPT_OPT_NOT_SCHEDULED = (
    "Optimization run could not be scheduled; start it again."
)
REASON_PROMPT_OPT_WORKER_LOST = (
    "Optimization worker stopped before completing this run."
)
REASON_AGENT_OPT_STALE = "Agent analyser worker stopped before completing this run."
REASON_TEST_EXEC_NOT_SCHEDULED = (
    "Simulation run could not be scheduled; start it again."
)
REASON_TEST_EXEC_WORKER_LOST = "Simulation worker stopped before completing this run."
REASON_ORPHANED_RESERVATION = (
    "Execution reservation expired before workflow handoff; start the rerun again."
)
REASON_CALL_EXEC_STRANDED = (
    "Call execution stopped updating before final status sync completed."
)
REASON_CALL_EXEC_TIMEOUT = "Call execution exceeded its maximum processing runtime."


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


def _call_execution_model():
    from simulate.models.test_execution import CallExecution

    return CallExecution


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


def workflow_running_by_id(workflow_id: str) -> bool:
    import simulate.temporal.client as client_module

    _check = getattr(client_module, "workflow_running_by_id", None)
    if _check is None:
        return False
    return bool(_check(workflow_id))


def sweep_stranded_prompt_optimiser_runs(
    now: datetime | None = None,
) -> dict[str, int]:
    """Fail active AgentPromptOptimiserRun rows whose workflow is gone."""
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


def _execution_metadata(execution: Any) -> dict[str, Any]:
    meta = getattr(execution, "execution_metadata", None)
    if isinstance(meta, dict):
        return meta
    fallback = getattr(execution, "metadata", None)
    return fallback if isinstance(fallback, dict) else {}


def is_sdk_owned_test_execution(execution: Any) -> bool:
    """Return True when an SDK caller drives this TestExecution without Temporal."""
    metadata = _execution_metadata(execution)
    sink = metadata.get("result_sink")
    if sink == "sdk":
        return True
    if sink in ("hosted_harness", "hosted_runner", "native_temporal"):
        return False
    if not hasattr(execution, "_meta"):
        return False
    from simulate.services.alk_simulate_ingestion import is_sdk_owned_execution

    return bool(is_sdk_owned_execution(execution))


def _hosted_harness_job_ids(execution: Any, metadata: dict[str, Any]) -> list[str]:
    job_ids: list[str] = []
    harness_job_id = metadata.get("harness_job_id")
    if harness_job_id is not None and str(harness_job_id).strip():
        job_ids.append(str(harness_job_id).strip())
    if hasattr(execution, "_meta"):
        from simulate.models.hosted_harness import HostedHarnessJob

        for related_id in HostedHarnessJob.no_workspace_objects.filter(
            test_execution_id=execution.id
        ).values_list("id", flat=True):
            sid = str(related_id)
            if sid not in job_ids:
                job_ids.append(sid)
    return job_ids


def _test_execution_latest_start(execution: Any, metadata: dict[str, Any]) -> datetime:
    candidates: list[datetime] = [execution.created_at]
    started_at = getattr(execution, "started_at", None)
    if isinstance(started_at, datetime):
        candidates.append(started_at)
    if metadata.get("active_rerun_workflow_id") and isinstance(
        getattr(execution, "updated_at", None), datetime
    ):
        candidates.append(execution.updated_at)
    return max(candidates)


def _test_execution_workflow_running(execution: Any, metadata: dict[str, Any]) -> bool:
    active_wf = metadata.get("active_rerun_workflow_id")
    if isinstance(active_wf, str) and active_wf.strip():
        if workflow_running_by_id(active_wf.strip()):
            return True
    for job_id in _hosted_harness_job_ids(execution, metadata):
        if workflow_running_by_id(f"hosted-harness-{job_id}"):
            return True
    return test_execution_workflow_running(str(execution.id))


def _executor_driven_executions(
    model: Any, active_statuses: list[str], current: datetime
) -> Iterator[Any]:
    """Open runs the platform started, oldest first, read page by page.

    A run that is left alone (an SDK caller's, or one whose workflow still
    runs) stays open, so a single page could hold only such runs for good and
    hide every stranded run behind them.
    """
    if not hasattr(model, "_meta"):
        yield from model.no_workspace_objects.filter(
            status__in=active_statuses,
            picked_up_by_executor=True,
            created_at__lte=current - START_GRACE,
        ).order_by("created_at")[:_BATCH_LIMIT]
        return

    from django.db.models import Q

    open_runs = (
        model.no_workspace_objects.filter(
            Q(picked_up_by_executor=True)
            | Q(execution_metadata__contains={"result_sink": "native_temporal"}),
            status__in=active_statuses,
            created_at__lte=current - START_GRACE,
        )
        .exclude(execution_metadata__contains={"result_sink": "sdk"})
        .order_by("created_at", "id")
    )
    after: Any = None
    deadline = time.monotonic() + 30.0
    for _ in range(_MAX_PAGES):
        page = open_runs
        if after is not None:
            page = page.filter(
                Q(created_at__gt=after.created_at)
                | Q(created_at=after.created_at, id__gt=after.id)
            )
        rows = list(page[:_BATCH_LIMIT])
        yield from rows
        if len(rows) < _BATCH_LIMIT or time.monotonic() >= deadline:
            return
        after = rows[-1]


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
    executions = _executor_driven_executions(model, active_statuses, current)

    counts = {"checked": 0, "failed": 0, "errors": 0}
    for execution in executions:
        counts["checked"] += 1
        try:
            if is_sdk_owned_test_execution(execution):
                continue
            metadata = _execution_metadata(execution)
            latest_start = _test_execution_latest_start(execution, metadata)
            if (current - latest_start) < START_GRACE:
                continue
            if _test_execution_workflow_running(execution, metadata):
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
                picked_up_by_executor=False,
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


def _claim_token_from_metadata(metadata: Any) -> str | None:
    from simulate.services.call_rerun import EVAL_ONLY_CLAIM_KEY

    if not isinstance(metadata, dict):
        return None
    claim = metadata.get(EVAL_ONLY_CLAIM_KEY)
    if not isinstance(claim, dict):
        return None
    token = claim.get("token")
    return token if isinstance(token, str) and token else None


def _reserved_executions_q(model: Any) -> Any:
    """Runs a workflow or an eval-only claim holds, or was about to hold.

    An open run without such a mark is no reservation and may be hard at work:
    a chat run moves on with its caller's messages, and a run whose finished
    calls are being graded has no workflow at all. The chat monitor and
    timeout close the first, the scoring sweep the second.
    """
    from django.db.models import Exists, OuterRef, Q

    from simulate.models.hosted_harness import HostedHarnessJob
    from simulate.services.alk_simulate_ingestion import (
        HOSTED_HARNESS_RESULT_SINK,
        HOSTED_RUNNER_RESULT_SINK,
        PLATFORM_RESULT_SINKS,
        RESULT_SINK_KEY,
    )
    from simulate.services.call_rerun import EVAL_ONLY_CLAIM_KEY

    platform_run = Q()
    for sink in PLATFORM_RESULT_SINKS:
        platform_run |= Q(execution_metadata__contains={RESULT_SINK_KEY: sink})
    # A hosted run is marked when it is created and keeps the mark for good, so
    # while its finished calls are graded the mark holds nothing. An older
    # environment run names no sink; its job says that it was hosted.
    hosted_run = (
        Q(execution_metadata__contains={RESULT_SINK_KEY: HOSTED_RUNNER_RESULT_SINK})
        | Q(execution_metadata__contains={RESULT_SINK_KEY: HOSTED_HARNESS_RESULT_SINK})
        | Q(
            Exists(
                HostedHarnessJob._base_manager.filter(test_execution_id=OuterRef("pk"))
            )
        )
    )
    hosted_scoring = Q(status=model.ExecutionStatus.EVALUATING) & hosted_run
    return (
        (Q(picked_up_by_executor=True) & ~hosted_scoring)
        | (Q(status=model.ExecutionStatus.RUNNING) & platform_run)
        # A rerun of evaluations on a run still RUNNING leaves its calls going,
        # so only a run it moved to EVALUATING is its reservation.
        | Q(
            status=model.ExecutionStatus.EVALUATING,
            execution_metadata__has_any_keys=[
                EVAL_ONLY_CLAIM_KEY,
                "active_rerun_workflow_id",
            ],
        )
    )


def sweep_orphaned_execution_reservations(
    now: datetime | None = None,
    *,
    organization_id: Any = None,
    batch_limit: int = _BATCH_LIMIT,
) -> dict[str, int]:
    """Terminalize bounded stale execution reservations with no active workflow or lease.

    Never starts workflows or paid work. Unknown scheduler responses fail safe
    (leave the execution untouched). When ``organization_id`` is provided, only
    executions belonging to that organization are inspected or mutated.
    """
    from django.db import transaction

    from simulate.services.call_rerun import (
        EVAL_ONLY_CLAIM_KEY,
        has_active_eval_only_claim,
    )

    current = _now(now)
    model = _test_execution_model()
    reservation_statuses = (
        model.ExecutionStatus.RUNNING,
        model.ExecutionStatus.EVALUATING,
    )
    reserved = _reserved_executions_q(model)
    qs = model.no_workspace_objects.filter(
        reserved, status__in=reservation_statuses
    ).exclude(execution_metadata__contains={"result_sink": "sdk"})
    if organization_id is not None:
        qs = qs.filter(run_test__organization_id=organization_id)
    candidates = list(qs.order_by("updated_at", "id")[:batch_limit])

    counts = {
        "checked": 0,
        "terminalized": 0,
        "skipped_leased": 0,
        "skipped_recent": 0,
        "skipped_active": 0,
        "skipped_changed": 0,
        "errors": 0,
    }
    cutoff = current - ORPHAN_RESERVATION_GRACE

    for execution in candidates:
        counts["checked"] += 1
        observed_meta = (
            dict(execution.execution_metadata)
            if isinstance(execution.execution_metadata, dict)
            else {}
        )
        if has_active_eval_only_claim(observed_meta, now=current):
            counts["skipped_leased"] += 1
            continue

        has_claim_entry = EVAL_ONLY_CLAIM_KEY in observed_meta
        if not has_claim_entry and execution.updated_at > cutoff:
            counts["skipped_recent"] += 1
            continue

        observed_claim_token = _claim_token_from_metadata(observed_meta)
        observed_active_wf = observed_meta.get("active_rerun_workflow_id")

        # Verify scheduler state outside any DB row lock; fail safe on any error.
        try:
            if is_sdk_owned_test_execution(execution):
                counts["skipped_active"] += 1
                continue
            if observed_active_wf and workflow_running_by_id(str(observed_active_wf)):
                counts["skipped_active"] += 1
                continue
            if any(
                workflow_running_by_id(f"hosted-harness-{job_id}")
                for job_id in _hosted_harness_job_ids(execution, observed_meta)
            ):
                counts["skipped_active"] += 1
                continue
            if test_execution_workflow_running(str(execution.id)):
                counts["skipped_active"] += 1
                continue
        except Exception:
            counts["errors"] += 1
            logger.exception(
                "orphaned_reservation_workflow_check_failed",
                test_execution_id=str(execution.id),
            )
            continue

        try:
            with transaction.atomic():
                lock_qs = model.no_workspace_objects.select_for_update(
                    skip_locked=True
                ).filter(reserved, id=execution.id)
                if organization_id is not None:
                    lock_qs = lock_qs.filter(run_test__organization_id=organization_id)
                locked = lock_qs.first()
                if locked is None or locked.status not in reservation_statuses:
                    counts["skipped_changed"] += 1
                    continue

                locked_meta = (
                    dict(locked.execution_metadata)
                    if isinstance(locked.execution_metadata, dict)
                    else {}
                )
                if has_active_eval_only_claim(locked_meta, now=current):
                    counts["skipped_leased"] += 1
                    continue

                locked_claim_token = _claim_token_from_metadata(locked_meta)
                locked_active_wf = locked_meta.get("active_rerun_workflow_id")
                if (
                    locked_claim_token != observed_claim_token
                    or locked_active_wf != observed_active_wf
                ):
                    counts["skipped_changed"] += 1
                    continue

                previous_status = locked.status
                locked_meta.pop(EVAL_ONLY_CLAIM_KEY, None)
                locked_meta.pop("active_rerun_workflow_id", None)
                locked_meta["rerun_dispatch_failed"] = REASON_ORPHANED_RESERVATION
                locked.execution_metadata = locked_meta
                locked.status = model.ExecutionStatus.FAILED
                locked.picked_up_by_executor = False
                locked.completed_at = current
                locked.error_reason = REASON_ORPHANED_RESERVATION
                locked.updated_at = current
                locked.save(
                    update_fields=[
                        "status",
                        "picked_up_by_executor",
                        "completed_at",
                        "error_reason",
                        "execution_metadata",
                        "updated_at",
                    ]
                )
                counts["terminalized"] += 1
                logger.warning(
                    "orphaned_execution_reservation_swept",
                    test_execution_id=str(locked.id),
                    previous_status=previous_status,
                    reason=REASON_ORPHANED_RESERVATION,
                )
        except Exception:
            counts["errors"] += 1
            logger.exception(
                "orphaned_reservation_sweep_failed",
                test_execution_id=str(execution.id),
            )

    return counts


def _run_test_model():
    from simulate.models.run_test import RunTest

    return RunTest


def sweep_stranded_call_executions(
    now: datetime | None = None,
) -> dict[str, int]:
    """Settle active CallExecution rows stranded after provider completion or workflow loss.

    When a call's parent TestExecution is already terminal or the call has been
    idle past ``CALL_EXECUTION_MAX_RUNTIME`` with no active Temporal workflow,
    promote calls that already received completion evidence (``ended_at`` or
    ``transcript_available``) to ``COMPLETED`` and fail the rest with a clear
    reason. Never disturbs SDK-owned runs, prompt-simulation / platform text
    chat runs owned by the chat sweeps, or runs with a live workflow.
    """
    from django.db.models import Q

    current = _now(now)
    call_model = _call_execution_model()
    exec_model = _test_execution_model()
    run_test_model = _run_test_model()
    active_statuses = [
        call_model.CallStatus.PENDING,
        call_model.CallStatus.REGISTERED,
        call_model.CallStatus.ONGOING,
        call_model.CallStatus.ANALYZING,
    ]
    terminal_exec_statuses = {
        exec_model.ExecutionStatus.COMPLETED,
        exec_model.ExecutionStatus.FAILED,
        exec_model.ExecutionStatus.CANCELLED,
    }
    workflow_sinks = ("native_temporal", "hosted_harness", "hosted_runner")
    workflow_driven_q = (
        Q(test_execution__picked_up_by_executor=True)
        | Q(
            test_execution__execution_metadata__contains={
                "result_sink": "native_temporal"
            }
        )
        | Q(
            test_execution__execution_metadata__contains={
                "result_sink": "hosted_harness"
            }
        )
        | Q(
            test_execution__execution_metadata__contains={
                "result_sink": "hosted_runner"
            }
        )
    )
    platform_text_chat_q = (
        Q(simulation_call_type=call_model.SimulationCallType.TEXT)
        & ~Q(
            test_execution__execution_metadata__contains={
                "result_sink": "hosted_harness"
            }
        )
        & ~Q(
            test_execution__execution_metadata__contains={
                "result_sink": "hosted_runner"
            }
        )
    )
    base_qs = (
        call_model.no_workspace_objects.filter(
            workflow_driven_q,
            status__in=active_statuses,
            deleted=False,
            updated_at__lte=current - CALL_EXECUTION_STALE_GRACE,
        )
        .exclude(test_execution__execution_metadata__contains={"result_sink": "sdk"})
        .exclude(
            test_execution__run_test__source_type=run_test_model.SourceTypes.PROMPT
        )
        .exclude(platform_text_chat_q)
        .select_related("test_execution")
        .order_by("updated_at", "id")
    )

    counts = {"checked": 0, "completed": 0, "failed": 0, "errors": 0}
    workflow_running_cache: dict[Any, bool] = {}
    cursor_updated_at: datetime | None = None
    cursor_id: Any = None
    settled = 0
    max_scanned = _BATCH_LIMIT * 20
    deadline = time.monotonic() + 30.0

    while (
        settled < _BATCH_LIMIT
        and counts["checked"] < max_scanned
        and time.monotonic() < deadline
    ):
        page_qs = base_qs
        if cursor_updated_at is not None:
            page_qs = page_qs.filter(
                Q(updated_at__gt=cursor_updated_at)
                | Q(updated_at=cursor_updated_at, id__gt=cursor_id)
            )
        batch = list(page_qs[:_BATCH_LIMIT])
        if not batch:
            break

        for call in batch:
            cursor_updated_at = call.updated_at
            cursor_id = call.id
            counts["checked"] += 1
            try:
                execution = getattr(call, "test_execution", None)
                if execution is not None and is_sdk_owned_test_execution(execution):
                    continue

                parent_terminal = (
                    execution is None or execution.status in terminal_exec_statuses
                )
                overdue = (current - call.updated_at) >= CALL_EXECUTION_MAX_RUNTIME
                metadata = (
                    _execution_metadata(execution) if execution is not None else {}
                )
                has_workflow_driver = bool(
                    execution is not None
                    and (
                        getattr(execution, "picked_up_by_executor", False)
                        or metadata.get("result_sink") in workflow_sinks
                    )
                )
                if not parent_terminal and (not overdue or not has_workflow_driver):
                    continue

                if execution is not None:
                    if execution.id not in workflow_running_cache:
                        workflow_running_cache[execution.id] = (
                            _test_execution_workflow_running(execution, metadata)
                        )
                    if workflow_running_cache[execution.id]:
                        continue

                has_completion_evidence = call.ended_at is not None or bool(
                    getattr(call, "transcript_available", False)
                )
                if has_completion_evidence:
                    updated = call_model.no_workspace_objects.filter(
                        id=call.id,
                        status__in=active_statuses,
                    ).update(
                        status=call_model.CallStatus.COMPLETED,
                        ended_at=call.ended_at or current,
                        updated_at=current,
                    )
                    if updated:
                        counts["completed"] += 1
                        settled += 1
                        logger.warning(
                            "stranded_call_execution_completed",
                            call_execution_id=str(call.id),
                            previous_status=call.status,
                        )
                else:
                    reason = call.ended_reason or (
                        REASON_CALL_EXEC_TIMEOUT
                        if overdue and not parent_terminal
                        else REASON_CALL_EXEC_STRANDED
                    )
                    updated = call_model.no_workspace_objects.filter(
                        id=call.id,
                        status__in=active_statuses,
                    ).update(
                        status=call_model.CallStatus.FAILED,
                        ended_at=current,
                        ended_reason=reason,
                        updated_at=current,
                    )
                    if updated:
                        counts["failed"] += 1
                        settled += 1
                        logger.warning(
                            "stranded_call_execution_failed",
                            call_execution_id=str(call.id),
                            previous_status=call.status,
                            reason=reason,
                        )
            except Exception:
                counts["errors"] += 1
                logger.exception(
                    "stranded_call_execution_sweep_failed",
                    call_execution_id=str(call.id),
                )
            if settled >= _BATCH_LIMIT or counts["checked"] >= max_scanned:
                break

        if len(batch) < _BATCH_LIMIT:
            break

    return counts


def sweep_stranded_runs(now: datetime | None = None) -> dict[str, dict[str, int]]:
    """Run all stranded-run sweeps with per-category failure isolation."""
    current = _now(now)
    results: dict[str, dict[str, int]] = {}
    for key, sweeper in (
        ("prompt_optimiser", sweep_stranded_prompt_optimiser_runs),
        ("agent_optimiser", sweep_stranded_agent_optimiser_runs),
        ("test_executions", sweep_stranded_test_executions),
        ("orphaned_reservations", sweep_orphaned_execution_reservations),
        ("call_executions", sweep_stranded_call_executions),
    ):
        try:
            results[key] = sweeper(now=current)
        except Exception:
            logger.exception("stranded_runs_sweep_category_failed", category=key)
            results[key] = {"checked": 0, "failed": 0, "errors": 1}
    return results
