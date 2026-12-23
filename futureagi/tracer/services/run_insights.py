"""Insights reports over the calls of one simulation run.

Every route for a run's reports goes through this module:

- ``resolve_run_scope`` finds the run the way the run pages and asks do (its
  organisation, its workspace, not deleted) or raises ``Http404``. It is the
  only resolver.
- ``run_configs`` and ``run_reports`` are the only reads of a run's configs
  and reports. Each filters on the run's own key and the organisation, so a
  report of another run, another organisation or Observe is never found
  through a run's address. ``run_reports`` also leaves out a report that read
  a call since deleted.
- ``finished_calls`` and ``run_is_finished`` say what a report may read.
- ``project_for_run`` gives the run's agent its hidden project, or refuses.

Observe's own lookups are ``tracer.views.insights.observe_config`` and
``observe_report``; each leaves a simulation run's rows out.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from django.db.models import Exists, OuterRef, QuerySet

from tracer.models.insights import InsightConfig, InsightRun, InsightUnit
from tracer.models.project import Project

# A report over more calls than this is refused, with the count.
MAX_CALLS = 500
# Default preview picks up to 3 readable calls from the oldest finished
# calls, scanning at most this many candidates so reads stay bounded.
PREVIEW_LIMIT = 3
PREVIEW_CANDIDATES = 30
NOT_FINISHED = "This run hasn't finished. Run a report once it has."
NO_CALLS = "This run has no finished calls to report on."
NO_AGENT = "This run has no agent, so a report can't be kept for it."
NO_PROJECT = "A place to keep this agent's reports couldn't be set up."


def too_many(count: int) -> str:
    return (
        f"A report reads every call and can take at most {MAX_CALLS}; "
        f"this run has {count}."
    )


class RunInsightsRefused(Exception):
    """The report can't be made; ``message`` is for the person."""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


@dataclass(frozen=True)
class RunScope:
    execution: Any
    organization: Any
    workspace_id: Any


def resolve_run_scope(request, test_execution_id) -> RunScope:
    """The run a request names, or ``Http404``: not in the caller's
    organisation or workspace, or deleted."""
    # Function-local: importing the run views loads every simulate view.
    from simulate.views.run_results_v3 import _execution_for_request

    execution = _execution_for_request(request, test_execution_id)
    organization = getattr(request, "organization", None) or request.user.organization
    workspace = getattr(request, "workspace", None)
    return RunScope(
        execution=execution,
        organization=organization,
        workspace_id=(
            workspace.id if workspace is not None else execution.run_test.workspace_id
        ),
    )


def run_configs(scope: RunScope) -> QuerySet:
    """The one read of a run's saved reports."""
    return InsightConfig.objects.filter(
        test_execution_id=scope.execution.id,
        organization=scope.organization,
        deleted=False,
    )


def _deleted_call_ids(scope: RunScope) -> list[str]:
    from simulate.models.test_execution import CallExecution

    return [
        str(pk)
        for pk in CallExecution._base_manager.filter(
            test_execution_id=scope.execution.id, deleted=True
        ).values_list("id", flat=True)
    ]


def run_reports(scope: RunScope) -> QuerySet:
    """The one read of a run's reports. A report that read a call which has
    since been deleted is not served."""
    reports = InsightRun.objects.filter(
        test_execution_id=scope.execution.id,
        organization=scope.organization,
        deleted=False,
    )
    gone = _deleted_call_ids(scope)
    if gone:
        reports = reports.exclude(
            Exists(
                InsightUnit.objects.filter(
                    run_id=OuterRef("pk"),
                    unit_id__in=gone,
                    status__in=("done", "failed"),
                )
            )
        )
    return reports


def run_is_finished(execution) -> bool:
    """Whether a report may be made over the run: the one test, used by the
    launch and by the count."""
    from simulate.models.test_execution import TestExecution

    return execution.status in (
        TestExecution.ExecutionStatus.COMPLETED,
        TestExecution.ExecutionStatus.FAILED,
        TestExecution.ExecutionStatus.CANCELLED,
    )


def _finished(scope: RunScope) -> QuerySet:
    from simulate.models.test_execution import CallExecution

    statuses = (
        CallExecution.CallStatus.COMPLETED,
        CallExecution.CallStatus.FAILED,
        CallExecution.CallStatus.CANCELLED,
    )
    return CallExecution._base_manager.filter(
        test_execution_id=scope.execution.id, deleted=False, status__in=statuses
    )


def finished_calls(scope: RunScope) -> list[tuple[str, Any]]:
    """The run's calls a report reads, oldest first, as (id, created_at)."""
    return [
        (str(pk), stamp)
        for pk, stamp in _finished(scope)
        .order_by("created_at", "id")
        .values_list("id", "created_at")
    ]


def finished_call_count(scope: RunScope) -> int:
    """How many calls a report on the run reads: a saved setup shows this, never
    Observe's default sample."""
    return _finished(scope).count()


def _has_transcript_text(turns: Any) -> bool:
    return any(
        isinstance(turn, dict) and str(turn.get("text") or "").strip()
        for turn in (turns or ())
    )


def preview_call_ids(
    scope: RunScope,
    *,
    limit: int = PREVIEW_LIMIT,
    max_candidates: int = PREVIEW_CANDIDATES,
) -> list[str]:
    """Up to ``limit`` oldest finished calls that have a non-empty transcript,
    scanning at most ``max_candidates`` calls with one shared evidence memo."""
    from simulate.services.call_evidence import (
        CallRefused,
        Kind,
        State,
        read_call_evidence,
    )

    candidates = (
        _finished(scope)
        .select_related("test_execution__run_test")
        .order_by("created_at", "id")[:max_candidates]
    )
    picked: list[str] = []
    shared: dict[str, Any] = {}
    for call in candidates:
        try:
            evidence = read_call_evidence(
                call,
                [Kind.TRANSCRIPT],
                organization_id=scope.organization.id,
                workspace_id=scope.workspace_id,
                shared=shared,
            )[Kind.TRANSCRIPT]
        except CallRefused:
            continue
        if evidence.state != State.PRESENT:
            continue
        if not _has_transcript_text(evidence.content):
            continue
        picked.append(str(call.id))
        if len(picked) >= limit:
            break
    return picked


def population_for(scope: RunScope) -> list[tuple[str, Any]]:
    """What a launch or a count reads: the run's finished calls. Refused when
    the run hasn't finished, has none, or has more than a report can read."""
    if not run_is_finished(scope.execution):
        raise RunInsightsRefused("run_not_finished", NOT_FINISHED, 409)
    calls = finished_calls(scope)
    if not calls:
        raise RunInsightsRefused("no_calls", NO_CALLS)
    if len(calls) > MAX_CALLS:
        raise RunInsightsRefused("too_many_calls", too_many(len(calls)))
    return calls


def project_for_run(scope: RunScope) -> Project:
    """The hidden project of the run's agent, made if it has none. Never
    another project: with no agent, or no project to be had, the report is
    refused."""
    from tracer.services.simulation_project import (
        SimulationProjectError,
        agent_of_run,
        ensure_simulation_project,
    )

    agent = agent_of_run(scope.execution)
    if agent is None:
        raise RunInsightsRefused("no_agent", NO_AGENT)
    try:
        return ensure_simulation_project(agent)
    except SimulationProjectError as exc:
        raise RunInsightsRefused("no_project", NO_PROJECT, 409) from exc
