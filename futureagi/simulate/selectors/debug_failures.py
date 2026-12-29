"""What Debug failures reads from a run: its connected and failing call counts, and
whether it already has an analysis."""

from typing import Any

from django.db.models import Count, Q

from simulate.models.agent_optimiser import AgentOptimiser
from simulate.models.agent_optimiser_run import AgentOptimiserRun
from simulate.models.test_execution import (
    CallExecution,
    CallExecutionSnapshot,
    TestExecution,
)
from simulate.services.run_results_v3_queries import GRADED_FAILURE, run_calls_queryset

_TEXT = CallExecution.SimulationCallType.TEXT
# A chat connected when it completed; a voice call when it ran for any time. Read per
# call: a hosted run's agent definition can carry a stale type, the call's own type is
# authoritative. Twin of the KPI view's run-level `connected_calls`.
CONNECTED = Q(simulation_call_type=_TEXT, status=CallExecution.CallStatus.COMPLETED) | (
    ~Q(simulation_call_type=_TEXT) & Q(duration_seconds__gt=0)
)


def connected_call_count(execution: TestExecution) -> int:
    return CallExecution.objects.filter(CONNECTED, test_execution=execution).count()


def connected_call_counts(execution_ids: list[Any]) -> dict[str, int]:
    """``connected_call_count`` for many runs in one query, by run id."""
    rows = (
        CallExecution.objects.filter(CONNECTED, test_execution_id__in=execution_ids)
        .values("test_execution_id")
        .annotate(connected=Count("id"))
        .order_by()
    )
    counts = {str(run_id): 0 for run_id in execution_ids}
    counts.update({str(row["test_execution_id"]): row["connected"] for row in rows})
    return counts


def failing_call_count(execution: TestExecution) -> int:
    return run_calls_queryset(execution).filter(GRADED_FAILURE).count()


def calls_replaced_since(execution_id, prepared_at) -> bool:
    return CallExecutionSnapshot.objects.filter(
        call_execution__test_execution_id=execution_id,
        rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
        snapshot_timestamp__gt=prepared_at,
    ).exists()


def has_debug_failures_analysis(execution: TestExecution) -> bool:
    """Check freshness without loading the analysis input and result on every KPI read.

    Only a full rerun replaces an attempt. A late worker changes updated_at,
    never the time the analysis was prepared.
    """
    if execution.agent_optimiser_id is None:
        return False
    prepared_at = (
        AgentOptimiserRun.objects.filter(
            agent_optimiser_id=execution.agent_optimiser_id
        )
        .order_by("-created_at")
        .values_list("created_at", flat=True)
        .first()
    )
    return prepared_at is not None and not calls_replaced_since(
        execution.pk, prepared_at
    )


def current_optimiser(execution: TestExecution) -> AgentOptimiser | None:
    return execution.agent_optimiser if has_debug_failures_analysis(execution) else None
