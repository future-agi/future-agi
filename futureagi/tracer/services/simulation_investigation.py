import json
import logging
import os
import uuid
from collections import Counter
from decimal import Decimal

from django.db import transaction
from django.db.models import (
    Exists,
    F,
    OuterRef,
    Prefetch,
    Q,
    prefetch_related_objects,
)
from django.utils import timezone

from simulate.models import SimulateEvalConfig
from simulate.models.test_execution import (
    CallExecution,
    CallExecutionSnapshot,
    CallTranscript,
    TestExecution,
)
from simulate.selectors.debug_failures import (
    CONNECTED,
    connected_call_count,
    failing_call_count,
)
from simulate.services.harness_scenarios import authored_scenarios_for_calls
from simulate.services.run_results_v3 import (
    build_evaluation_catalog,
    call_scenario_sources,
    eval_rows,
    row_level_columns,
)
from simulate.services.run_results_v3_queries import GRADED_FAILURE, run_calls_queryset
from tfc.utils.api_errors import ApiErrorCode
from tracer.ee_boundary import (
    TraceInvestigationUsagePricing,
    plan_credit_amount,
    price_trace_investigation_usage,
)
from tracer.models.project import Project, ProjectSourceChoices
from tracer.models.trace_error_analysis import TraceErrorGroup
from tracer.models.trace_investigation import (
    InvestigationWorkload,
    TraceInvestigationAttempt,
    TraceInvestigationAttemptStatus,
    TraceInvestigationFinding,
    TraceInvestigationJob,
    TraceInvestigationJobState,
    TraceInvestigationReport,
)
from tracer.services.simulation_diagnosis import build_diagnosis
from tracer.services.trace_investigation_billing import billed_cost

logger = logging.getLogger(__name__)

_DEFAULT_CONNECTED_CALL_COUNT = connected_call_count
_DEFAULT_FAILING_CALL_COUNT = failing_call_count

# Typical raw LLM cost (USD) of one Omega simulation-call investigation
# (2-5 reader turns). Multiplied by readable_call_count and converted via
# price_trace_investigation_usage so markup and OSS/non-cloud gating match
# actual billing.
_ESTIMATED_CALL_COST_USD_LOW = Decimal("0.005")
_ESTIMATED_CALL_COST_USD_HIGH = Decimal("0.015")


class SimulationInvestigationConflict(Exception):
    # A refusal of the rule names its own code; any other conflict is generic.
    def __init__(self, message: str, code: str = ApiErrorCode.CONFLICT) -> None:
        super().__init__(message)
        self.code = code


class SimulationInvestigationUsageDenied(Exception):
    def __init__(
        self,
        message: str,
        *,
        status_code: int = 402,
        code: str = "usage_limit_exceeded",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code


def _check_simulation_investigation_usage(organization_id, call_count: int) -> None:
    """Enforce org AI credits and pause budgets before queueing paid reads."""
    if not organization_id or call_count <= 0:
        return
    from tracer.ee_boundary import check_usage

    result = check_usage(
        str(organization_id), "trace_error_analysis", amount=float(call_count)
    )
    if getattr(result, "allowed", True):
        return
    reason = getattr(result, "reason", None) or "Usage limit exceeded"
    reason_lower = str(reason).lower()
    is_rate_or_paused = (
        getattr(result, "http_status", None) == 429
        or "rate" in reason_lower
        or "pause" in reason_lower
    )
    status_code = 429 if is_rate_or_paused else 402
    code = getattr(result, "code", None) or (
        "budget_paused" if "pause" in reason_lower else "usage_limit_exceeded"
    )
    raise SimulationInvestigationUsageDenied(
        str(reason), status_code=status_code, code=str(code)
    )


# Fewer connected calls than this and a diagnosis has too little to read. The
# frontend's debugFailuresRule.ts holds the same number and words.
MIN_CONNECTED_CALLS = 15
TOO_FEW_CALLS = (
    f"You need at least {MIN_CONNECTED_CALLS} connected calls to debug failures."
)
NOTHING_FAILED = "Nothing failed in this run, so there’s nothing to debug."
RUN_IN_PROGRESS = "Diagnosis is available once every call in this run finishes."
CALLS_UNFINISHED = (
    "Some calls in this run didn’t finish, so Debug failures can’t read it."
)
PROJECT_DELETED = "This run’s Debug failures project was deleted, so it can’t be read."


def _run_project(execution: TestExecution) -> Project | None:
    """The run's diagnosis project, found by the run it reads, not by its name.

    A user can rename or delete it, and the run's jobs stay in it either way. An
    older build made a copy after a rename or delete and read the calls again
    there, so of the projects that carry the run's id, deleted or not, the one
    holding the most usable reads is the run's; on a tie, the oldest.
    """
    workspace_id = execution.run_test.workspace_id
    workspace_filter = (
        Q(workspace_id__isnull=True)
        if workspace_id is None
        else Q(workspace_id=workspace_id)
    )
    projects = list(
        Project.all_objects.filter(
            workspace_filter,
            organization_id=execution.run_test.organization_id,
            trace_type="experiment",
            source=ProjectSourceChoices.SIMULATOR.value,
            metadata__simulation_test_execution_id=str(execution.id),
        ).order_by("created_at", "id")
    )
    if len(projects) < 2:
        return projects[0] if projects else None
    usable = Counter(
        TraceInvestigationJob.no_workspace_objects.filter(
            project__in=projects,
            test_execution_id=execution.id,
            workload_type=InvestigationWorkload.SIMULATION_TEST_EXECUTION,
            current_report__isnull=False,
        )
        .exclude(current_report__execution_status="failed")
        .values_list("project_id", flat=True)
    )
    # max keeps the first of equals, so a tie goes to the oldest.
    return max(projects, key=lambda project: usable[project.id])


def _project_for_execution(execution: TestExecution) -> Project:
    project = _run_project(execution)
    if project is None:
        project, _ = Project.objects.get_or_create(
            organization_id=execution.run_test.organization_id,
            workspace_id=execution.run_test.workspace_id,
            name=f"Simulation Debug {execution.id}",
            deleted=False,
            trace_type="experiment",
            defaults={
                "model_type": "Numeric",
                "source": ProjectSourceChoices.SIMULATOR.value,
                "user_id": None,
                "metadata": {"simulation_test_execution_id": str(execution.id)},
            },
        )
    if project.source != ProjectSourceChoices.SIMULATOR.value or (
        project.metadata or {}
    ).get("simulation_test_execution_id") != str(execution.id):
        raise SimulationInvestigationConflict(
            "Simulation investigation project has an invalid execution scope"
        )
    return project


_TERMINAL_CALL_STATUSES = (
    CallExecution.CallStatus.COMPLETED,
    CallExecution.CallStatus.FAILED,
    CallExecution.CallStatus.CANCELLED,
)
# A run in one of these makes no more calls. A failed or cancelled run is read
# like a completed one.
FINISHED_RUN_STATUSES = (
    TestExecution.ExecutionStatus.COMPLETED,
    TestExecution.ExecutionStatus.FAILED,
    TestExecution.ExecutionStatus.CANCELLED,
)


def _readable_calls_queryset(
    execution: TestExecution, hidden_calls: frozenset = frozenset()
):
    """Calls in ``execution`` that Debug failures will read (and charge for)."""
    # A cancel closes the calls it stopped before they began. One that never
    # connected has nothing to read, so it gets no paid read. A chat connects
    # only when it completes, so a chat the cancel closed mid-run loses its
    # read on purpose; a voice call that ran for any time keeps it.
    qs = CallExecution.objects.filter(
        test_execution_id=execution.id, deleted=False
    ).exclude(Q(status=CallExecution.CallStatus.CANCELLED) & ~CONNECTED)
    if hidden_calls:
        qs = qs.exclude(id__in=hidden_calls)
    return qs


def retire_call_investigations(call_ids) -> None:
    """Under the call reset transaction, fence old leases without queuing paid work."""
    jobs = TraceInvestigationJob.no_workspace_objects.filter(
        workload_type=InvestigationWorkload.SIMULATION_TEST_EXECUTION,
        call_execution_id__in=call_ids,
    )
    reports = list(
        jobs.select_for_update()
        .order_by("id")
        .values_list("current_report_id", flat=True)
    )
    if not reports:
        return
    _retire_reports(reports)
    jobs.update(
        generation=F("generation") + 1,
        state=TraceInvestigationJobState.CANCELLED,
        current_report=None,
        # Drop any scheduled retry delay. Only an explicit request sets a new start.
        not_before=F("created_at"),
        updated_at=timezone.now(),
    )


def _retire_reports(report_ids) -> None:
    from tracer.models.trace_grouping import TraceGroupingWork
    from tracer.services.grouping.lifecycle import deproject_retired_report

    reports = TraceInvestigationReport.no_workspace_objects.filter(id__in=report_ids)
    reports.update(is_current=False)
    # A grouping worker may already hold a batch including this report.
    grouped = TraceGroupingWork.no_workspace_objects.filter(report_id__in=report_ids)
    for report in reports.filter(id__in=grouped.values("report_id")).order_by(
        "project_id", "id"
    ):
        deproject_retired_report(report)


def _simulation_jobs(execution):
    # A call keeps its id across attempts. Compare the generation's scheduled
    # start, not the time its report landed. This also covers pre-existing reruns.
    replaced = CallExecutionSnapshot.objects.filter(
        call_execution_id=OuterRef("call_execution_id"),
        rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
        snapshot_timestamp__gt=OuterRef("not_before"),
    )
    return TraceInvestigationJob.objects.filter(
        test_execution=execution,
        workload_type=InvestigationWorkload.SIMULATION_TEST_EXECUTION,
    ).annotate(replaced=Exists(replaced))


def ensure_simulation_investigation(
    execution: TestExecution,
    *,
    force: bool = False,
) -> list[TraceInvestigationJob]:
    """Create one durable job per readable call of a finished execution; re-arm
    failed ones.

    Refuses to start a diagnosis of a run that debug_failures_refusal refuses. A
    diagnosis such a run already has is returned unchanged while any of its calls
    is read or in flight. The same holds once the run's project is deleted.
    """
    with transaction.atomic():
        execution = (
            TestExecution.objects.select_for_update()
            .select_related("run_test")
            .get(pk=execution.pk)
        )
        earlier = list(
            _simulation_jobs(execution)
            .select_for_update(of=("self",))
            .select_related("current_report")
        )
        from tfc.routers import force_primary

        with force_primary():
            live_call_ids = list(
                CallExecution.objects.filter(
                    test_execution_id=execution.id, deleted=False
                )
                .order_by("created_at", "id")
                .values_list("id", flat=True)
            )
            refusal = debug_failures_refusal(execution, call_ids=live_call_ids)
            # The rule stops new spend, not a diagnosis already made: that one stays
            # readable as it is, with no call read again. One with no call read or
            # in flight has nothing to show, so it is refused like a new one.
            if refusal is not None:
                if not any(job.replaced for job in earlier) and any(
                    not _unread(job) for job in earlier
                ):
                    return earlier
                raise refusal
            project = _project_for_execution(execution)
            existing = {
                job.call_execution_id: job
                for job in earlier
                if job.project_id == project.id
            }
            if project.deleted:
                # Reads written into a deleted project never group, so it gets none:
                # a diagnosis it already holds stays readable as it is.
                if not any(job.replaced for job in existing.values()) and any(
                    not _unread(job) for job in existing.values()
                ):
                    return list(existing.values())
                raise SimulationInvestigationConflict(PROJECT_DELETED)
            if force and any(
                job.state
                in (
                    TraceInvestigationJobState.WAITING,
                    TraceInvestigationJobState.RUNNING,
                )
                for job in existing.values()
            ):
                return list(existing.values())
            readable = _readable_calls_queryset(execution).filter(id__in=live_call_ids)
            call_ids = list(
                readable.order_by("created_at", "id").values_list("id", flat=True)
            )
            pending_count = sum(
                1
                for call_id in call_ids
                if force
                or call_id not in existing
                or existing[call_id].replaced
                or _unread(existing[call_id])
            )
            if pending_count > 0:
                _check_simulation_investigation_usage(
                    execution.run_test.organization_id, pending_count
                )
            now = timezone.now()
            jobs = []
            for call_id in call_ids:
                job = existing.get(call_id)
                if job is None:
                    job = TraceInvestigationJob.objects.create(
                        project=project,
                        test_execution=execution,
                        call_execution_id=call_id,
                        organization_id=execution.run_test.organization_id,
                        workspace_id=execution.run_test.workspace_id,
                        workload_type=InvestigationWorkload.SIMULATION_TEST_EXECUTION,
                        not_before=now,
                    )
                elif force or job.replaced or _unread(job):
                    preserve_report = (
                        force
                        and not job.replaced
                        and job.current_report is not None
                        and job.current_report.execution_status != "failed"
                    )
                    if job.replaced and job.current_report_id:
                        _retire_reports([job.current_report_id])
                        job.current_report = None
                    _rearm(job, now, preserve_current_report=preserve_report)
                jobs.append(job)
            return jobs


def _has_failing_call(execution: TestExecution, call_ids: list | None = None) -> bool:
    qs = run_calls_queryset(execution)
    if call_ids is not None:
        qs = qs.filter(id__in=call_ids)
    return qs.filter(GRADED_FAILURE).exists()


def debug_failures_refusal(
    execution: TestExecution,
    *,
    call_ids: list | None = None,
) -> SimulationInvestigationConflict | None:
    """Why a new diagnosis of this run would find nothing, or None. Run
    Simulation's optimiser analysis refuses the same runs.

    A run is read once it is finished and every call in it is terminal. A
    finished run can keep calls that no step ever closes, so that case has its
    own words.
    """
    if execution.status not in FINISHED_RUN_STATUSES:
        return SimulationInvestigationConflict(
            RUN_IN_PROGRESS, code="execution_not_completed"
        )
    live_qs = CallExecution.objects.filter(
        test_execution_id=execution.id, deleted=False
    )
    if call_ids is not None:
        live_qs = live_qs.filter(id__in=call_ids)
    if live_qs.exclude(status__in=_TERMINAL_CALL_STATUSES).exists():
        return SimulationInvestigationConflict(
            CALLS_UNFINISHED, code="execution_calls_unfinished"
        )
    if call_ids is not None and connected_call_count is _DEFAULT_CONNECTED_CALL_COUNT:
        connected = live_qs.filter(CONNECTED).count()
    else:
        connected = connected_call_count(execution)
    if connected < MIN_CONNECTED_CALLS:
        return SimulationInvestigationConflict(
            TOO_FEW_CALLS, code="investigation_too_few_calls"
        )
    if failing_call_count is _DEFAULT_FAILING_CALL_COUNT:
        has_failure = _has_failing_call(execution, call_ids=call_ids)
    else:
        has_failure = bool(failing_call_count(execution))
    if not has_failure:
        return SimulationInvestigationConflict(
            NOTHING_FAILED, code="investigation_nothing_failed"
        )
    return None


def _unread(job: TraceInvestigationJob) -> bool:
    """The call's analysis ended without a usable report: cancelled or failed."""
    return job.state == TraceInvestigationJobState.CANCELLED or (
        job.state == TraceInvestigationJobState.COMPLETED
        and job.current_report is not None
        and job.current_report.execution_status == "failed"
    )


def _rearm(
    job: TraceInvestigationJob,
    now,
    *,
    preserve_current_report: bool = False,
) -> None:
    """Queue a call's investigation again as a fresh generation."""
    update_fields = ["generation", "state", "not_before", "updated_at"]
    if not preserve_current_report and job.current_report is not None:
        job.current_report.is_current = False
        job.current_report.save(update_fields=["is_current", "updated_at"])
        job.current_report = None
        update_fields.append("current_report")
    job.generation += 1
    job.state = TraceInvestigationJobState.WAITING
    job.not_before = now
    job.save(update_fields=update_fields)


def retry_unread_call_once(job: TraceInvestigationJob, now) -> None:
    """Read a call again when its first analysis ended unread, before anyone sees it.

    Most are a hiccup (unparseable model output, an upstream error, a read that
    outlived its lease) that a second read clears; one that repeats is left for
    the user to retry. A call whose project was deleted is not read again: those
    reports never group.
    """
    first = TraceInvestigationReport.no_workspace_objects.filter(job=job).count() == 1
    if first and _unread(job) and not job.project.deleted:
        _rearm(job, now)


def _finding_payload(finding, clusters: dict, goals: set[str]) -> dict:
    group = clusters.get(finding.cluster_id)
    requirement = finding.requirement.requirement_id if finding.requirement else None
    return {
        "id": str(finding.id),
        "kind": finding.kind,
        "statement": finding.statement,
        "recovery": finding.recovery,
        "category": finding.category,
        "group_label": finding.group_label,
        "fix_layer": finding.fix_layer,
        "confidence": finding.confidence,
        "goal": requirement if requirement in goals else None,
        "cluster": (
            {
                "id": str(group.id),
                "cluster_id": group.cluster_id,
                "title": group.title,
                "error_type": group.error_type,
            }
            if group
            else None
        ),
        "evidence": [
            {
                "evidence_id": link.evidence.evidence_id,
                "call_execution_id": (
                    str(link.evidence.call_execution_id)
                    if link.evidence.call_execution_id
                    else None
                ),
                "excerpt": link.evidence.excerpt,
            }
            for link in finding.traceinvestigationfindingevidence_set.all()
        ],
    }


_EMPTY_DIAGNOSIS = {
    "summary": None,
    "goals": [],
    "one_offs": [],
    "eval_disagreements": [],
    "scoring_warning": None,
}


def _safe_price_usage(
    raw_cost_usd: Decimal, org_id: object = None
) -> TraceInvestigationUsagePricing:
    """The price of a model cost, as ``org_id``'s plan is billed for it."""
    try:
        pricing = price_trace_investigation_usage(raw_cost_usd)
        if not pricing.applicable or pricing.credit_amount is None:
            return pricing
        return TraceInvestigationUsagePricing(
            True,
            plan_credit_amount(org_id, pricing.credit_amount, raw_cost_usd),
            pricing.reason,
        )
    except Exception:
        logger.warning("debug_analysis_cost_pricing_failed", exc_info=True)
        return TraceInvestigationUsagePricing(False, None, "pricing_error")


def _estimated_cost_payload(
    calls_count: int, *, already_run: bool, org_id: object = None
) -> dict:
    if calls_count <= 0:
        probe = _safe_price_usage(Decimal("0.01"))
        if not probe.applicable:
            return {
                "status": "unavailable",
                "credits": None,
                "credits_max": None,
                "calls_count": 0,
                "already_run": already_run,
            }
        return {
            "status": "estimated",
            "credits": 0.0,
            "credits_max": 0.0,
            "calls_count": 0,
            "already_run": already_run,
        }
    low = _safe_price_usage(_ESTIMATED_CALL_COST_USD_LOW * calls_count, org_id)
    high = _safe_price_usage(_ESTIMATED_CALL_COST_USD_HIGH * calls_count, org_id)
    if (
        not low.applicable
        or not high.applicable
        or low.credit_amount is None
        or high.credit_amount is None
    ):
        return {
            "status": "unavailable",
            "credits": None,
            "credits_max": None,
            "calls_count": calls_count,
            "already_run": already_run,
        }
    return {
        "status": "estimated",
        "credits": round(float(low.credit_amount), 2),
        "credits_max": round(float(high.credit_amount), 2),
        "calls_count": calls_count,
        "already_run": already_run,
    }


def _debug_analysis_cost(
    execution: TestExecution,
    *,
    status: str,
    jobs: list[TraceInvestigationJob],
    reports: list[TraceInvestigationReport],
    hidden_calls: frozenset = frozenset(),
) -> dict:
    """Read-only credit estimate or settled spend for Debug failures.

    Never creates investigation jobs or emits billing events. Uses the run's
    readable call count (same predicate as ``ensure_simulation_investigation``),
    never ``failing_call_count``.
    """
    org_id = execution.run_test.organization_id
    if status == "completed":
        prefetch_related_objects(reports, "gateway_calls")
        priced_costs = [
            billed_cost(report.cost_usd, report.gateway_calls.all(), report.created_at)
            for report in reports
            if report.cost_usd is not None
        ]
        calls_count = len(jobs)
        if not priced_costs:
            return {
                "status": "unavailable",
                "credits": None,
                "credits_max": None,
                "calls_count": calls_count,
                "already_run": True,
            }
        total_usd = sum(priced_costs, Decimal("0"))
        if total_usd <= 0:
            probe = _safe_price_usage(Decimal("0.01"))
            if not probe.applicable:
                return {
                    "status": "unavailable",
                    "credits": None,
                    "credits_max": None,
                    "calls_count": calls_count,
                    "already_run": True,
                }
            return {
                "status": "actual",
                "credits": 0.0,
                "credits_max": None,
                "calls_count": calls_count,
                "already_run": True,
            }
        pricing = _safe_price_usage(total_usd, org_id)
        if not pricing.applicable or pricing.credit_amount is None:
            return {
                "status": "unavailable",
                "credits": None,
                "credits_max": None,
                "calls_count": calls_count,
                "already_run": True,
            }
        return {
            "status": "actual",
            "credits": round(float(pricing.credit_amount), 2),
            "credits_max": None,
            "calls_count": calls_count,
            "already_run": True,
        }
    if status in ("pending", "running"):
        return _estimated_cost_payload(len(jobs), already_run=True, org_id=org_id)
    readable = _readable_calls_queryset(execution, hidden_calls)
    if status == "not_requested" and jobs:
        # Partial rerun: unchanged successful and in-flight calls cost nothing extra.
        readable = readable.exclude(
            id__in=[job.call_execution_id for job in jobs if not _unread(job)]
        )
    readable_count = readable.count()
    return _estimated_cost_payload(readable_count, already_run=False, org_id=org_id)


# A run can hold thousands of calls, so the failure message stays short: each
# reason is cut, and only the first reasons and call IDs are written out.
_CALL_ERROR_LIMIT = 200
_FAILURE_REASON_LIMIT = 300
_FAILURE_REASONS_SHOWN = 10
_FAILURE_CALL_IDS_SHOWN = 5


def _shortened(text: str, limit: int) -> str:
    """The text on one line, never longer than the limit."""
    line = " ".join(text.split())
    return line if len(line) <= limit else f"{line[: limit - 3]}..."


def _call_count(count: int) -> str:
    return "1 call" if count == 1 else f"{count} calls"


def _failure_reason(job: TraceInvestigationJob, cancellation_reason: str) -> str:
    """Why the call's analysis ended unread, or "" when nothing recorded it.

    The call's ``ended_reason`` is not used: it says how the conversation stopped,
    which is set on calls that went well too.
    """
    report = job.current_report
    if report is not None and (reason := (report.error_message or "").strip()):
        return reason
    if reason := cancellation_reason.strip():
        return reason
    call = job.call_execution
    if call is not None and (reason := (call.error_message or "").strip()):
        return f"The call's own error: {_shortened(reason, _CALL_ERROR_LIMIT)}"
    return ""


def _failure_group(reason: str, call_ids: list[str]) -> str:
    shown = ", ".join(call_ids[:_FAILURE_CALL_IDS_SHOWN])
    hidden = len(call_ids) - _FAILURE_CALL_IDS_SHOWN
    more = f" and {hidden} more" if hidden > 0 else ""
    return f"{reason} ({_call_count(len(call_ids))}: {shown}{more})"


def _failure_message(jobs: list[TraceInvestigationJob]) -> str:
    """Why no call of the run could be read, with every failed call accounted for."""
    # Only the current generation's attempt explains the current failure.
    cancellation_reasons: dict[uuid.UUID, str] = dict(
        TraceInvestigationAttempt.no_workspace_objects.filter(
            job__in=jobs, generation=F("job__generation")
        )
        .exclude(cancellation_reason="")
        .values_list("job_id", "cancellation_reason")
    )
    if len(jobs) == 1:
        reason = _failure_reason(jobs[0], cancellation_reasons.get(jobs[0].id, ""))
        return reason or "Debug analysis could not read 1 call. Retry the analysis."

    grouped_details: dict[str, list[str]] = {}
    unexplained: list[str] = []
    for job in jobs:
        call_id = str(job.call_execution_id)
        reason = _failure_reason(job, cancellation_reasons.get(job.id, ""))
        if reason:
            label = _shortened(reason, _FAILURE_REASON_LIMIT)
            grouped_details.setdefault(label, []).append(call_id)
        else:
            unexplained.append(call_id)

    groups = list(grouped_details.items())
    parts = [
        _failure_group(reason, call_ids)
        for reason, call_ids in groups[:_FAILURE_REASONS_SHOWN]
    ]
    hidden_groups = groups[_FAILURE_REASONS_SHOWN:]
    if hidden_groups:
        noun = "reason" if len(hidden_groups) == 1 else "reasons"
        hidden_calls = sum(len(call_ids) for _, call_ids in hidden_groups)
        parts.append(f"{len(hidden_groups)} more {noun} ({_call_count(hidden_calls)})")
    if unexplained:
        parts.append(
            _failure_group("no reason recorded; retry the analysis", unexplained)
        )
    return f"Debug analysis failed for {_call_count(len(jobs))}: {' | '.join(parts)}"


def debug_analysis_state(
    execution: TestExecution, hidden_calls: frozenset = frozenset()
) -> dict:
    """The run's analysis: every call's current report rolled up into one view.

    ``hidden_calls`` are left out as if the run never had them: their analysis, their
    verdicts, and any cluster that also groups one of them, whose title can describe
    it."""
    run_jobs = _simulation_jobs(execution)
    project = _run_project(execution)
    if project is not None:
        # A copy of the project made after a rename or delete read the same calls
        # again; only the run's own project counts each call once.
        run_jobs = run_jobs.filter(project=project)
    run_jobs = run_jobs.select_related("current_report", "call_execution").order_by(
        "call_execution__created_at", "call_execution_id"
    )
    jobs = [job for job in run_jobs if job.call_execution_id not in hidden_calls]
    replaced = [job.call_execution_id for job in jobs if job.replaced]
    if replaced:
        jobs = [job for job in jobs if not job.replaced]
    if not jobs or (
        replaced
        and _readable_calls_queryset(execution).filter(id__in=replaced).exists()
    ):
        return {
            "test_execution_id": str(execution.id),
            "status": "not_requested",
            "job_id": None,
            "generation": None,
            "error_message": None,
            "report": None,
            "findings": [],
            "cost": _debug_analysis_cost(
                execution,
                status="not_requested",
                jobs=jobs,
                reports=[],
                hidden_calls=hidden_calls,
            ),
            **_EMPTY_DIAGNOSIS,
        }
    reports = [job.current_report for job in jobs if job.current_report is not None]
    succeeded = [report for report in reports if report.execution_status != "failed"]
    in_flight = [
        job
        for job in jobs
        if job.state
        in (TraceInvestigationJobState.WAITING, TraceInvestigationJobState.RUNNING)
    ]
    if any(job.state == TraceInvestigationJobState.RUNNING for job in in_flight):
        status = "running"
    elif in_flight:
        status = "pending"
    elif not succeeded:
        status = "failed"
    else:
        status = "completed"
    error_message = None
    if status == "failed":
        error_message = _failure_message(jobs)

    # Findings follow the run's call order, then each report's own order.
    order = {report.id: index for index, report in enumerate(succeeded)}
    findings = sorted(
        TraceInvestigationFinding.objects.filter(report__in=succeeded)
        .select_related("requirement", "report__job")
        .prefetch_related(
            "traceinvestigationfindingevidence_set__evidence", "attributions"
        ),
        key=lambda finding: (order[finding.report_id], finding.ordinal),
    )
    shared = (
        set(
            TraceInvestigationFinding.objects.filter(
                cluster_id__in={f.cluster_id for f in findings if f.cluster_id},
                report__job__call_execution_id__in=hidden_calls,
            ).values_list("cluster_id", flat=True)
        )
        if hidden_calls
        else set()
    )
    clusters = {
        group.id: group
        for group in TraceErrorGroup.objects.filter(
            id__in={f.cluster_id for f in findings if f.cluster_id} - shared,
            target_type="simulation",
            test_execution=execution,
            deleted=False,
        )
    }
    # A finding is filed under a goal only when that goal is one its call was
    # authored to test, so a model-invented requirement name never becomes one.
    reported = [job for job in jobs if job.current_report in succeeded]
    authored = _authored_goals(execution, [job.call_execution for job in reported])
    goals_by_report = {
        job.current_report_id: set(
            (authored.get(job.call_execution_id) or {}).get("sub_goals", [])
        )
        for job in reported
    }
    finding_goal = {
        finding.id: finding.requirement.requirement_id
        for finding in findings
        if finding.requirement
        and finding.requirement.requirement_id in goals_by_report[finding.report_id]
    }
    # A call whose own analysis failed is not "no issues": it is unread.
    unanalyzed = frozenset(
        job.call_execution_id
        for job in jobs
        if job not in in_flight and job.current_report not in succeeded
    )
    diagnosis = build_diagnosis(
        execution,
        findings,
        finding_goal,
        clusters,
        unanalyzed=unanalyzed,
        hidden_calls=hidden_calls,
    )
    grouping = {report.grouping_status for report in succeeded}
    latest = max(reports, key=lambda report: report.recorded_at) if reports else None
    outcomes = {report.outcome for report in succeeded}
    return {
        "test_execution_id": str(execution.id),
        "status": status,
        "generation": max(job.generation for job in jobs),
        "job_id": None,
        "error_message": error_message,
        "report": (
            {
                "id": str(latest.id),
                "execution_status": "completed" if succeeded else "failed",
                "outcome": (
                    "failure"
                    if "failure" in outcomes
                    else "success"
                    if outcomes == {"success"}
                    else "unknown"
                ),
                "coverage": {
                    "scope": "simulation_test_execution",
                    "observed_call_count": len(reports),
                    "read_complete": not in_flight
                    and len(reports) == len(jobs)
                    and all(report.read_complete for report in succeeded),
                },
                "error_message": error_message,
                "grouping_status": (
                    "pending"
                    if "pending" in grouping
                    else "failed"
                    if "failed" in grouping
                    else "completed"
                ),
                "recorded_at": latest.recorded_at.isoformat(),
            }
            if latest
            else None
        ),
        "findings": [
            _finding_payload(finding, clusters, goals_by_report[finding.report_id])
            for finding in findings
        ],
        "cost": _debug_analysis_cost(
            execution,
            status=status,
            jobs=jobs,
            reports=reports,
            hidden_calls=hidden_calls,
        ),
        **diagnosis,
    }


def _authored_goals(execution: TestExecution, calls: list) -> dict:
    """What each call was authored to test, so findings name the goal they break."""
    return {
        call_id: _goals_payload(scenario)
        for call_id, scenario in authored_scenarios_for_calls(
            execution.run_test_id, calls, test_execution_id=execution.id
        ).items()
    }


def _goals_payload(scenario) -> dict | None:
    if scenario is None:
        return None
    return {
        "use_case": scenario.use_case or None,
        "sub_goals": [str(goal) for goal in scenario.sub_goals or []],
        "expected_outcome": scenario.tests or None,
    }


# The caller's situation and persona each stay a few kilobytes, so a page of
# calls keeps room under the control payload limit. Authored values are far
# shorter; only an outsized one is cut, and the cut says so.
_CALLER_TEXT_LIMIT = 4000


def _situation(scenario, classic: dict | None = None) -> str | None:
    """What the scenario set the simulated caller up to want and know."""
    instruction = scenario.instruction if scenario is not None else ""
    if not instruction.strip() and classic is not None:
        instruction = str(classic.get("scenario_details") or "")
    return _capped(instruction, _CALLER_TEXT_LIMIT) if instruction.strip() else None


def _persona(scenario, classic: dict | None = None) -> dict | None:
    """Who the simulated caller is, as authored or resolved from classic row data.

    The whole persona, not ``HostedHarnessProvider._PERSONA_FIELDS``: those are the
    six traits an amend may change, and they leave out the caller's name, whether
    it switches language, and the languages and identifiers under ``metadata``.
    """
    persona = scenario.persona if scenario is not None else None
    if scenario is None and classic is not None:
        persona = classic.get("persona_details")
        if isinstance(persona, str):
            persona = {"name": persona} if persona.strip() else None
    if not isinstance(persona, dict) or not persona:
        return None
    if len(json.dumps(persona, separators=(",", ":"))) <= _CALLER_TEXT_LIMIT:
        return persona
    # The worker accepts only an object, so an outsized persona keeps its keys and
    # each value gets an even share of the limit.
    share = _CALLER_TEXT_LIMIT // len(persona)
    return {key: _capped(value, share) for key, value in persona.items()}


# A recorded tool call as the worker accepts it; long values are cut so one
# verbose tool cannot crowd out the transcript, and a call's tool calls stop at a
# total that keeps its evidence page under the control payload limit.
_TOOL_CALL_FIELDS = ("name", "arguments", "result", "ok", "error", "refused")
_TOOL_CALL_TEXT_LIMIT = 4000
_TOOL_CALL_LIMIT = 500
_TOOL_CALLS_BYTES_LIMIT = 256_000


def _capped(value, limit: int = _TOOL_CALL_TEXT_LIMIT):
    """Cut a value to the text limit; a dict or list is cut as its JSON text."""
    text = value if isinstance(value, str) else json.dumps(value, separators=(",", ":"))
    if len(text) <= limit:
        return value
    cut = len(text) - limit
    return f"{text[:limit]}... [{cut} more characters]"


def _agent_prompt(call: CallExecution, execution: TestExecution) -> str | None:
    """The configured prompt of the agent version the call ran.

    call_metadata's agent_prompt can be a fragment of it, so it is only the
    fallback. Nothing else from the version snapshot leaves the platform.
    """
    version = call.agent_version or execution.agent_version
    snapshot = (version.configuration_snapshot or {}) if version else {}
    metadata = call.call_metadata or {}
    prompt = snapshot.get("description") or metadata.get("agent_prompt")
    return prompt if isinstance(prompt, str) and prompt.strip() else None


def _within_tool_call_limits(calls: list) -> list:
    """The tool calls that fit, with a last entry saying how many did not.

    Without that entry the investigator could read a cut list as the agent never
    having called the tools that were left out.
    """
    kept, used = [], 0
    for entry in calls:
        used += len(json.dumps(entry, separators=(",", ":")).encode())
        if used > _TOOL_CALLS_BYTES_LIMIT or len(kept) == _TOOL_CALL_LIMIT:
            break
        kept.append(entry)
    if len(kept) == len(calls):
        return calls
    kept = kept[: _TOOL_CALL_LIMIT - 1]
    omitted = len(calls) - len(kept)
    return [
        *kept,
        {
            "name": "tool_calls_omitted",
            "result": f"{omitted} more recorded tool calls are not shown: "
            "this list stops at its size limit.",
        },
    ]


def _tool_calls(call: CallExecution) -> list | None:
    """The provider's recorded tool calls, or None when no provider recorded any.

    None and [] differ: an empty list says the agent called no tools, while a
    call whose tools ran outside the provider has no tool record at all.
    """
    recorded, calls = False, []
    for data in (call.provider_call_data or {}).values():
        if not isinstance(data, dict) or "tool_calls" not in data:
            continue
        recorded = True
        for item in data.get("tool_calls") or []:
            name = item.get("name") if isinstance(item, dict) else None
            if not isinstance(name, str) or not name.strip() or len(name) > 256:
                continue
            entry = {
                key: _capped(item[key]) for key in _TOOL_CALL_FIELDS if key in item
            }
            start = item.get("start_time_ms")
            valid_time = isinstance(start, (int, float)) and not isinstance(start, bool)
            if valid_time and start >= 0:
                entry["start_time_ms"] = start
            calls.append(entry)
    return _within_tool_call_limits(calls) if recorded else None


# The worker's evidence validator accepts only the four original keys on each
# evaluation until its release that reads ``category``. Sending the key earlier
# would refuse every evidence page, so it stays off until that worker is live.
EVAL_CATEGORY_ENV = "SIMULATION_EVIDENCE_EVAL_CATEGORY"


def _send_evaluation_category() -> bool:
    return os.getenv(EVAL_CATEGORY_ENV, "").strip().lower() in {"1", "true", "yes"}


def _evaluation_category(call: CallExecution, evaluation_id: str) -> str:
    """Keep authored sub-goal checks distinct from standalone eval outputs."""
    outputs = call.eval_outputs if isinstance(call.eval_outputs, dict) else {}
    item = outputs.get(evaluation_id)
    if (
        isinstance(item, dict)
        and item.get("source") == "harness"
        and item.get("kind") in {"judge", "checkpoint"}
    ):
        return "sub_goal"
    return "evaluation"


def simulation_evidence_page(
    *, attempt_id: uuid.UUID, lease_token: str, cursor: int
) -> dict:
    from tracer.services.trace_investigation import _token_digest

    if cursor < 0:
        raise SimulationInvestigationConflict("Invalid evidence cursor")
    attempt = (
        TraceInvestigationAttempt.no_workspace_objects.select_related(
            "job__project",
            "job__test_execution__run_test",
            "job__test_execution__agent_version",
        )
        .filter(
            id=attempt_id,
            job__workload_type=InvestigationWorkload.SIMULATION_TEST_EXECUTION,
            status=TraceInvestigationAttemptStatus.CLAIMED,
            lease_expires_at__gt=timezone.now(),
            lease_token_digest=_token_digest(lease_token),
        )
        .first()
    )
    if attempt is None or attempt.generation != attempt.job.generation:
        raise SimulationInvestigationConflict("Attempt is not active")
    execution = attempt.job.test_execution
    if execution is None or execution.status not in FINISHED_RUN_STATUSES:
        raise SimulationInvestigationConflict("Execution evidence is unavailable")
    job = attempt.job
    project = job.project
    if (
        job.organization_id != execution.run_test.organization_id
        or job.workspace_id != execution.run_test.workspace_id
        or project.organization_id != job.organization_id
        or project.workspace_id != job.workspace_id
        or project.source != ProjectSourceChoices.SIMULATOR.value
        or (project.metadata or {}).get("simulation_test_execution_id")
        != str(execution.id)
    ):
        raise SimulationInvestigationConflict(
            "Execution evidence is outside claim scope"
        )
    # The job investigates one call, the way a trace job investigates one trace.
    calls_qs = (
        CallExecution.no_workspace_objects.filter(
            id=job.call_execution_id,
            test_execution_id=execution.id,
            status__in=_TERMINAL_CALL_STATUSES,
            deleted=False,
        )
        .select_related("scenario", "agent_version")
        .prefetch_related(
            Prefetch(
                "transcripts",
                queryset=CallTranscript.no_workspace_objects.order_by(
                    "start_time_ms", "id"
                ),
            )
        )
        .order_by("created_at", "id")
    )
    total = calls_qs.count()
    if cursor > total:
        raise SimulationInvestigationConflict("Evidence cursor is outside the result")
    rows = list(calls_qs[cursor : cursor + 20])
    send_category = _send_evaluation_category()
    authored = authored_scenarios_for_calls(
        execution.run_test_id, rows, test_execution_id=execution.id
    )
    classic_rows = [call for call in rows if authored.get(call.id) is None]
    if classic_rows:
        harness_scenarios, dimensions = call_scenario_sources(classic_rows)
        classic_columns = {
            call.id: row_level_columns(call, harness_scenarios, dimensions)
            for call in classic_rows
        }
    else:
        classic_columns = {}
    _, live_eval_ids = build_evaluation_catalog(execution)
    live_eval_configs = {
        str(config.id): config
        for config in SimulateEvalConfig.objects.filter(
            id__in=live_eval_ids, deleted=False
        ).select_related("eval_template")
    }
    calls = []
    for call in rows:
        tool_calls = _tool_calls(call)
        scenario = authored.get(call.id)
        classic = classic_columns.get(call.id)
        calls.append(
            {
                "call_execution_id": str(call.id),
                "status": call.status,
                "simulation_call_type": call.simulation_call_type,
                "scenario": call.scenario.name,
                "call_summary": call.call_summary,
                "error_message": call.error_message,
                "ended_reason": call.ended_reason,
                "transcript": [
                    {
                        "id": str(entry.id),
                        "speaker": entry.speaker_role,
                        "content": entry.content,
                        "start_time": entry.start_time_ms / 1000,
                        "end_time": entry.end_time_ms / 1000,
                    }
                    for entry in call.transcripts.all()
                ],
                "goals": _goals_payload(scenario),
                # The simulated caller's setup, so the investigator judges the agent's
                # replies against what that caller needed. The agent never saw these.
                "situation": _situation(scenario, classic),
                "persona": _persona(scenario, classic),
                # The run's own verdicts: Omega explains how a goal broke, the
                # evals decide whether it did. Each is tagged as an authored
                # sub-goal check or a separate eval once the worker reads it.
                "evaluations": [
                    {
                        "name": row["name"],
                        "value": None if row["value"] is None else str(row["value"]),
                        "passed": row["passed"],
                        "reason": row["reason"],
                        **(
                            {"category": _evaluation_category(call, row["id"])}
                            if send_category
                            else {}
                        ),
                    }
                    for row in eval_rows(call, live_eval_configs)
                ],
                # What the agent was told and what its tools returned, so the
                # investigator can check its turns against both.
                "agent_prompt": _agent_prompt(call, execution),
                **({"tool_calls": tool_calls} if tool_calls is not None else {}),
            }
        )
    payload = {"calls": calls, "next_cursor": cursor + len(calls), "total_calls": total}
    if len(json.dumps(payload, separators=(",", ":")).encode()) > 1_800_000:
        raise SimulationInvestigationConflict(
            "Evidence page exceeds the control payload limit"
        )
    return payload
