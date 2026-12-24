"""What a settled Run left unfinished, and whether it can be resumed."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Literal, TypedDict, cast

from django.db.models import (
    BooleanField,
    Case,
    Max,
    OuterRef,
    Prefetch,
    QuerySet,
    Subquery,
    Value,
    When,
)
from django.db.models.fields.json import KeyTextTransform, KeyTransform

from simulate.constants.hosted_harness import USER_CANCELED
from simulate.constants.run_unfinished import RUN_STATUS_REASONS, UnfinishedReason
from simulate.models import (
    CallExecution,
    HostedHarnessAttempt,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessStageOutput,
    TestExecution,
)
from simulate.selectors.environment_documents import version_contract
from simulate.selectors.live_run_status import resolve_human_scenario_name
from simulate.selectors.stage_outputs import stage_output
from simulate.services.harness_tool_reach import production_only
from simulate.services.harness_usage import (
    NATIVE_RUN_BUDGET_KEY,
    is_billable_receipt,
)
from simulate.services.hosted_harness import PLATFORM_FAILURE_DOMAINS
from simulate.services.scenario_faults import scenario_key

TERMINAL_JOB_STATES = (
    HostedHarnessJob.State.COMPLETED,
    HostedHarnessJob.State.FAILED,
    HostedHarnessJob.State.CANCELED,
)
# A run whose transport and grading have both ended, so a resume races neither.
SETTLED_RUN_STATUSES = (
    TestExecution.ExecutionStatus.COMPLETED,
    TestExecution.ExecutionStatus.FAILED,
    TestExecution.ExecutionStatus.CANCELLED,
)
NON_COMPLETED_SETTLED_STATUSES = (
    TestExecution.ExecutionStatus.FAILED,
    TestExecution.ExecutionStatus.CANCELLED,
)
_RUN_STATUS_REASON_SET = frozenset(RUN_STATUS_REASONS)
_RUN_STATUS_REASON_VALUES = {reason.value: reason for reason in RUN_STATUS_REASONS}
_METADATA_STATUS_REASON = "status_reason"
# Where a Run's resumes are recorded, on the run itself: the job's payload goes to the sandbox.
RESUMES = "resumes"

_TTL_EXCEEDED = "ttl_exceeded"
_TERMINAL_EVENT_LOST = "terminal_event_lost"
_USAGE_EXHAUSTED = "usage_exhausted"
_JOB_USAGE_FAILURE_CODES = frozenset({"usage_limit", _USAGE_EXHAUSTED})
_RECEIPT_START_DOMAINS = frozenset(
    {"agent", "environment", "simulator", "grading", "artifact"}
)
_JOB_START_DOMAINS = frozenset({"agent", "environment", "simulator"})


_REASON_ORDER = {reason: index for index, reason in enumerate(UnfinishedReason.values)}


@dataclass(frozen=True)
class UnfinishedReasonCount:
    reason: UnfinishedReason
    count: int


@dataclass(frozen=True)
class UnfinishedSummary:
    count: int
    total: int
    reasons: tuple[UnfinishedReasonCount, ...]
    resumable: bool


class ResumePlanTrial(TypedDict):
    scenario_key: str
    scenario_name: str
    trial_index: int


@dataclass(frozen=True)
class ResumePlan:
    unfinished: list[ResumePlanTrial]
    finished_count: int
    external_action_tools: list[str]


@dataclass(frozen=True)
class ResumeState:
    resumable: bool
    finished: int | None
    unfinished: int | None
    history: list[dict[str, Any]]
    retried_count: int = 0


def retried_trial_attempt_numbers(job: HostedHarnessJob | None) -> list[int]:
    """Resolve per-trial attempt numbers for multi-attempt hosted jobs."""
    if job is None or int(job.current_attempt_number or 1) <= 1:
        return []
    current_attempt = max(1, int(job.current_attempt_number or 1))
    metadata = job.payload.get("metadata") if isinstance(job.payload, dict) else None
    raw_rerun_keys = (
        metadata.get("rerun_execution_keys") if isinstance(metadata, dict) else None
    )
    rerun_keys = (
        {key for key in raw_rerun_keys if isinstance(key, str) and key}
        if isinstance(raw_rerun_keys, list)
        else set()
    )
    max_receipt_attempt_by_exec: dict[Any, int] = {
        row["execution_id"]: int(row["max_attempt"] or 1)
        for row in HostedHarnessReceipt.no_workspace_objects.filter(
            job=job,
            execution_id__isnull=False,
        )
        .values("execution_id")
        .annotate(max_attempt=Max("attempt_number"))
    }
    attempts: list[int] = []
    for (
        execution_id,
        execution_key,
    ) in HostedHarnessExecution.no_workspace_objects.filter(job=job).values_list(
        "id", "execution_key"
    ):
        receipt_attempt = max_receipt_attempt_by_exec.get(execution_id)
        if receipt_attempt is not None:
            attempts.append(max(1, receipt_attempt))
        elif execution_key in rerun_keys:
            attempts.append(current_attempt)
        else:
            attempts.append(1)
    return attempts


def compute_retried_count(
    *,
    history: list[dict[str, Any]],
    job: HostedHarnessJob | None = None,
    trial_attempt_numbers: Sequence[int] | None = None,
) -> int:
    from_trials = (
        sum(1 for num in trial_attempt_numbers if isinstance(num, int) and num > 1)
        if trial_attempt_numbers is not None
        else 0
    )
    rerun_keys_count = 0
    if job is not None and isinstance(job.payload, dict):
        metadata = job.payload.get("metadata")
        if isinstance(metadata, dict):
            rerun_keys = metadata.get("rerun_execution_keys")
            if isinstance(rerun_keys, list) and (
                int(job.current_attempt_number or 1) > 1 or bool(history)
            ):
                rerun_keys_count = sum(
                    1 for key in rerun_keys if isinstance(key, str) and key
                )
    history_calls = 0
    for entry in history:
        if isinstance(entry, dict):
            calls = entry.get("calls")
            if isinstance(calls, int) and not isinstance(calls, bool) and calls > 0:
                history_calls = max(history_calls, calls)
    return max(from_trials, rerun_keys_count, history_calls)


@dataclass(frozen=True)
class Resumable:
    job: HostedHarnessJob
    unfinished: list[HostedHarnessExecution]
    finished_count: int = 0


@dataclass(frozen=True)
class ResumeRefused:
    code: str
    message: str


def _partition_executions(
    job: HostedHarnessJob,
) -> tuple[list[HostedHarnessExecution], int]:
    """Split a Run's trials into unfinished executions and the finished count using
    billing's exact receipt rule."""
    finished = {
        execution_id
        for execution_id, status, call, failure_domain in (
            HostedHarnessReceipt.no_workspace_objects.filter(
                job=job, execution__isnull=False
            ).values_list(
                "execution_id", "status", "body__call", "body__failure__domain"
            )
        )
        if is_billable_receipt(status, call, failure_domain)
    }
    executions = list(
        HostedHarnessExecution.no_workspace_objects.filter(job=job)
        .select_related("source_scenario")
        .only(
            "id",
            "job_id",
            "execution_key",
            "trial_index",
            "call_execution_id",
            "source_scenario_id",
            "source_scenario__id",
            "source_scenario__scenario_key",
            "source_scenario__name",
            "source_scenario__number",
        )
        .order_by("execution_key")
    )
    unfinished = [execution for execution in executions if execution.id not in finished]
    return unfinished, len(executions) - len(unfinished)


def unfinished_executions(job: HostedHarnessJob) -> list[HostedHarnessExecution]:
    """The calls of a Run that did not finish: those it was not charged for. That is no
    result yet, a skipped one, a call that never started, or one the platform's own failure
    ended. Billing reads the same rule, so a resume never runs a call that was charged."""
    unfinished, _ = _partition_executions(job)
    return unfinished


def _run_jobs(execution_ids: list[Any]) -> QuerySet[HostedHarnessJob]:
    return HostedHarnessJob.no_workspace_objects.filter(
        test_execution_id__in=execution_ids,
        environment__isnull=False,
        fix_run__isnull=True,
        evidence_reproducing__isnull=True,
    ).order_by("pk")


def _resumable_jobs(execution_ids: list[Any]) -> QuerySet[HostedHarnessJob]:
    return _run_jobs(execution_ids).select_related(
        "agent_version", "environment_version", "suite_version", "assembled_bundle"
    )


def _str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _receipt_unfinished_reason(
    call: Any,
    failure_domain: str | None,
    failure_code: str | None,
) -> UnfinishedReason | None:
    if failure_code == USER_CANCELED:
        return UnfinishedReason.STOPPED
    if failure_code == _USAGE_EXHAUSTED:
        return UnfinishedReason.USAGE_LIMIT
    if failure_domain in PLATFORM_FAILURE_DOMAINS:
        return UnfinishedReason.PLATFORM_ERROR
    if not call and failure_domain in _RECEIPT_START_DOMAINS:
        return UnfinishedReason.COULD_NOT_START
    return None


def _job_unfinished_reason(job: dict[str, Any]) -> UnfinishedReason:
    cancel_reason = _str_or_none(job.get("cancel_reason"))
    attempt_reason = _str_or_none(job.get("attempt_reason"))
    failure_code = _str_or_none(job.get("failure_code"))
    failure_domain = _str_or_none(job.get("failure_domain"))
    usage_limit_allowed = _str_or_none(job.get("usage_limit_allowed"))
    usage_error_code = _str_or_none(job.get("usage_limit_error_code")) or None
    state = job.get("state")

    if cancel_reason == USER_CANCELED or attempt_reason == USER_CANCELED:
        return UnfinishedReason.STOPPED
    if cancel_reason == _TTL_EXCEEDED or attempt_reason == _TTL_EXCEEDED:
        return UnfinishedReason.TIMED_OUT
    usage_refused = usage_limit_allowed == "false" or usage_error_code is not None
    usage_kind = (
        _classify_usage_limit(
            {
                "allowed": False if usage_limit_allowed == "false" else None,
                "error_code": usage_error_code,
            }
        )
        if usage_refused
        else None
    )
    if (
        job.get("limit_reached_at") is not None
        or usage_kind is not None
        or failure_code in _JOB_USAGE_FAILURE_CODES
    ):
        return UnfinishedReason.USAGE_LIMIT
    if usage_refused or failure_code == "usage_check_failed":
        return UnfinishedReason.PLATFORM_ERROR
    if (
        failure_domain in PLATFORM_FAILURE_DOMAINS
        or attempt_reason == _TERMINAL_EVENT_LOST
    ):
        return UnfinishedReason.PLATFORM_ERROR
    if state == HostedHarnessJob.State.COMPLETED:
        return UnfinishedReason.NOT_STARTED
    if state == HostedHarnessJob.State.FAILED and failure_domain in _JOB_START_DOMAINS:
        return UnfinishedReason.COULD_NOT_START
    return UnfinishedReason.OTHER


def _settled_job_rows(
    execution_ids: list[Any], *, run_jobs_only: bool = True
) -> list[dict[str, Any]]:
    attempt_reason_subquery = HostedHarnessAttempt.no_workspace_objects.filter(
        job=OuterRef("pk"),
        attempt_number=OuterRef("current_attempt_number"),
    ).values("terminal_reason")[:1]
    usage_limit_transform = KeyTransform(
        "usage_limit", KeyTransform("metadata", "payload")
    )
    base_qs = (
        _run_jobs(execution_ids)
        if run_jobs_only
        else HostedHarnessJob.no_workspace_objects.filter(
            test_execution_id__in=execution_ids
        ).order_by("pk")
    )
    extra_fields = (
        ()
        if run_jobs_only
        else ("environment_id", "fix_run_id", "evidence_reproducing")
    )
    return list(
        base_qs.filter(state__in=TERMINAL_JOB_STATES)
        .annotate(
            failure_domain=KeyTextTransform("domain", "failure"),
            failure_code=KeyTextTransform("code", "failure"),
            usage_limit_allowed=KeyTextTransform("allowed", usage_limit_transform),
            usage_limit_error_code=KeyTextTransform(
                "error_code", usage_limit_transform
            ),
            has_policy_endpoint=Case(
                When(payload__metadata__has_key="policy_endpoint", then=Value(True)),
                default=Value(False),
                output_field=BooleanField(),
            ),
            attempt_reason=Subquery(attempt_reason_subquery),
        )
        .values(
            "id",
            "test_execution_id",
            "state",
            "cancel_reason",
            "limit_reached_at",
            "failure_domain",
            "failure_code",
            "usage_limit_allowed",
            "usage_limit_error_code",
            "has_policy_endpoint",
            "agent_version__deleted",
            "environment_version__deleted",
            "suite_version__deleted",
            "assembled_bundle__deleted",
            "attempt_reason",
            *extra_fields,
        )
        .order_by()
    )


def _is_resumable_scope_row(row: dict[str, Any]) -> bool:
    return (
        row.get("environment_id") is not None
        and row.get("fix_run_id") is None
        and row.get("evidence_reproducing") is None
        and not row.get("has_policy_endpoint")
    )


def _job_row_has_deleted_pin(row: dict[str, Any]) -> bool:
    return bool(
        row.get("agent_version__deleted")
        or row.get("environment_version__deleted")
        or row.get("suite_version__deleted")
        or row.get("assembled_bundle__deleted")
    )


def _unfinished_from_job_rows(
    execution_list: list[TestExecution],
    job_rows: list[dict[str, Any]],
) -> dict[Any, UnfinishedSummary | None]:
    summaries: dict[Any, UnfinishedSummary | None] = {
        execution.id: None for execution in execution_list
    }
    if not job_rows:
        return summaries

    jobs_by_id = {
        row["id"]: row for row in job_rows if not row.get("has_policy_endpoint")
    }
    if not jobs_by_id:
        return summaries
    job_fallback_reason = {
        job_id: _job_unfinished_reason(row) for job_id, row in jobs_by_id.items()
    }
    totals: Counter[Any] = Counter()
    reasons_by_job: dict[Any, Counter[UnfinishedReason]] = {}

    for row in (
        HostedHarnessExecution.no_workspace_objects.filter(job_id__in=list(jobs_by_id))
        .values(
            "job_id",
            "receipt__status",
            "receipt__body__call",
            "receipt__body__failure__domain",
            "receipt__body__failure__code",
        )
        .order_by()
    ):
        job_id = row["job_id"]
        totals[job_id] += 1
        receipt_status = row["receipt__status"]
        if receipt_status is None or receipt_status == "skipped":
            reason = job_fallback_reason[job_id]
        else:
            call = row["receipt__body__call"]
            failure_domain = _str_or_none(row["receipt__body__failure__domain"])
            if is_billable_receipt(receipt_status, call, failure_domain):
                continue
            failure_code = _str_or_none(row["receipt__body__failure__code"])
            reason = (
                _receipt_unfinished_reason(call, failure_domain, failure_code)
                or job_fallback_reason[job_id]
            )
        reasons_by_job.setdefault(job_id, Counter())[reason] += 1

    for job_id, job_row in jobs_by_id.items():
        total = totals.get(job_id, 0)
        reason_counts = reasons_by_job.get(job_id)
        if not total or not reason_counts:
            continue
        ordered_reasons = tuple(
            UnfinishedReasonCount(reason=reason, count=count)
            for reason, count in sorted(
                reason_counts.items(),
                key=lambda item: (-item[1], _REASON_ORDER[item[0]]),
            )
        )
        summaries[job_row["test_execution_id"]] = UnfinishedSummary(
            count=sum(reason_counts.values()),
            total=total,
            reasons=ordered_reasons,
            resumable=(
                job_row["state"] in TERMINAL_JOB_STATES
                and not _job_row_has_deleted_pin(job_row)
            ),
        )
    return summaries


def _fallback_status_reason_from_fields(
    recorded_reason: Any,
    native_budget: Any,
) -> UnfinishedReason | None:
    recorded = _RUN_STATUS_REASON_VALUES.get(recorded_reason)
    if recorded is not None:
        return recorded
    if isinstance(native_budget, dict):
        if native_budget.get("limit_reached_at") or (
            _classify_usage_limit(native_budget.get("usage_limit")) is not None
        ):
            return UnfinishedReason.USAGE_LIMIT
        if _has_usage_refusal(native_budget.get("usage_limit")):
            return UnfinishedReason.PLATFORM_ERROR
    return None


def _fallback_status_reason(execution: TestExecution) -> UnfinishedReason | None:
    metadata = execution.execution_metadata
    recorded_reason = (
        metadata.get(_METADATA_STATUS_REASON) if isinstance(metadata, dict) else None
    )
    native_budget = (
        metadata.get(NATIVE_RUN_BUDGET_KEY) if isinstance(metadata, dict) else None
    )
    return _fallback_status_reason_from_fields(recorded_reason, native_budget)


def _execution_metadata_is_deferred(execution: TestExecution) -> bool:
    get_deferred = getattr(execution, "get_deferred_fields", None)
    return callable(get_deferred) and "execution_metadata" in get_deferred()


def _deferred_fallback_status_reasons(
    execution_ids: list[Any],
) -> dict[Any, UnfinishedReason | None]:
    if not execution_ids:
        return {}
    rows = (
        TestExecution.no_workspace_objects.filter(id__in=execution_ids)
        .annotate(
            _meta_status_reason=KeyTextTransform(
                _METADATA_STATUS_REASON, "execution_metadata"
            ),
            _meta_native_budget=KeyTransform(
                NATIVE_RUN_BUDGET_KEY, "execution_metadata"
            ),
        )
        .values("id", "_meta_status_reason", "_meta_native_budget")
    )
    return {
        row["id"]: _fallback_status_reason_from_fields(
            row.get("_meta_status_reason"),
            row.get("_meta_native_budget"),
        )
        for row in rows
    }


def _status_reasons_from_job_rows(
    execution_list: list[TestExecution],
    job_rows: Iterable[dict[str, Any]],
) -> dict[Any, UnfinishedReason | None]:
    reasons: dict[Any, UnfinishedReason | None] = {
        execution.id: None for execution in execution_list
    }
    jobs_by_execution = {row["test_execution_id"]: row for row in job_rows}
    deferred_fallback_ids: list[Any] = []
    for execution in execution_list:
        if execution.status not in NON_COMPLETED_SETTLED_STATUSES:
            continue
        job_row = jobs_by_execution.get(execution.id)
        if job_row is not None:
            reason = _job_unfinished_reason(job_row)
            reasons[execution.id] = reason if reason in _RUN_STATUS_REASON_SET else None
        elif _execution_metadata_is_deferred(execution):
            deferred_fallback_ids.append(execution.id)
        else:
            reasons[execution.id] = _fallback_status_reason(execution)
    if deferred_fallback_ids:
        reasons.update(_deferred_fallback_status_reasons(deferred_fallback_ids))
    return reasons


def unfinished_summaries(
    executions: Iterable[TestExecution],
) -> dict[Any, UnfinishedSummary | None]:
    """Unfinished calls of each settled hosted run, grouped by reason, in at most two queries."""
    execution_list = list(executions)
    settled_ids = [
        execution.id
        for execution in execution_list
        if execution.status in SETTLED_RUN_STATUSES
    ]
    if not settled_ids:
        return {execution.id: None for execution in execution_list}
    job_rows = _settled_job_rows(settled_ids, run_jobs_only=True)
    return _unfinished_from_job_rows(execution_list, job_rows)


def status_reasons(
    executions: Iterable[TestExecution],
) -> dict[Any, UnfinishedReason | None]:
    """Run-level reason a failed or cancelled run ended, in at most one query."""
    execution_list = list(executions)
    ended_ids = [
        execution.id
        for execution in execution_list
        if execution.status in NON_COMPLETED_SETTLED_STATUSES
    ]
    if not ended_ids:
        return {execution.id: None for execution in execution_list}
    job_rows = _settled_job_rows(ended_ids, run_jobs_only=False)
    return _status_reasons_from_job_rows(execution_list, job_rows)


def unfinished_and_status_reasons(
    executions: Iterable[TestExecution],
) -> tuple[
    dict[Any, UnfinishedSummary | None],
    dict[Any, UnfinishedReason | None],
]:
    """Both ``unfinished_summaries`` and ``status_reasons`` over one shared job query."""
    execution_list = list(executions)
    settled_ids = [
        execution.id
        for execution in execution_list
        if execution.status in SETTLED_RUN_STATUSES
    ]
    if not settled_ids:
        empty_unfinished: dict[Any, UnfinishedSummary | None] = {
            execution.id: None for execution in execution_list
        }
        empty_reasons: dict[Any, UnfinishedReason | None] = {
            execution.id: None for execution in execution_list
        }
        return empty_unfinished, empty_reasons
    all_job_rows = _settled_job_rows(settled_ids, run_jobs_only=False)
    resumable_scope_rows = [row for row in all_job_rows if _is_resumable_scope_row(row)]
    return (
        _unfinished_from_job_rows(execution_list, resumable_scope_rows),
        _status_reasons_from_job_rows(execution_list, all_job_rows),
    )


def resumable_job(test_execution: TestExecution) -> HostedHarnessJob | None:
    """The saved-environment Run behind this run, if it is one a user can resume. A fix's
    check run belongs to its fix, and only the fix may run it again."""
    return cast(HostedHarnessJob | None, _resumable_jobs([test_execution.id]).first())


# ``check_resume`` reads the run's job itself unless the caller already has it.
_READ_JOB: Any = object()


def _classify_usage_limit(
    usage_limit: Any,
) -> Literal["run_limit", "org_limit"] | None:
    if not isinstance(usage_limit, dict):
        return None
    if not (usage_limit.get("allowed") is False or bool(usage_limit.get("error_code"))):
        return None
    code = usage_limit.get("error_code")
    if code == "RUN_CREDIT_LIMIT":
        return "run_limit"
    # Transient pricing/DB check errors fail closed without falsely labeling the run
    # as stopped by the organization's plan allowance.
    if code == "usage_check_failed":
        return None
    return "org_limit"


def _has_usage_refusal(usage_limit: Any) -> bool:
    return isinstance(usage_limit, dict) and (
        usage_limit.get("allowed") is False or bool(usage_limit.get("error_code"))
    )


def job_stopped_by_usage_limit(
    job: HostedHarnessJob,
) -> Literal["run_limit", "org_limit"] | None:
    """Whether a run-limit or org-allowance refusal stopped this job."""
    if job.limit_reached_at is not None:
        return "run_limit"
    usage_limit = ((job.payload or {}).get("metadata") or {}).get("usage_limit")
    return _classify_usage_limit(usage_limit)


def job_has_usage_refusal(job: HostedHarnessJob) -> bool:
    """Whether any usage-gate refusal (run limit, org limit, or check failure) stopped this job."""
    if job.limit_reached_at is not None:
        return True
    usage_limit = ((job.payload or {}).get("metadata") or {}).get("usage_limit")
    return _has_usage_refusal(usage_limit)


def native_stopped_by_usage_limit(
    test_execution: TestExecution,
) -> Literal["run_limit", "org_limit"] | None:
    """Whether a run-limit or org-allowance refusal stopped a native voice run."""
    budget = (test_execution.execution_metadata or {}).get(NATIVE_RUN_BUDGET_KEY)
    if not isinstance(budget, dict):
        return None
    if budget.get("limit_reached_at"):
        return "run_limit"
    return _classify_usage_limit(budget.get("usage_limit"))


def native_has_usage_refusal(test_execution: TestExecution) -> bool:
    """Whether any usage-gate refusal (run limit, org limit, or check failure) stopped a native run."""
    budget = (test_execution.execution_metadata or {}).get(NATIVE_RUN_BUDGET_KEY)
    if not isinstance(budget, dict):
        return False
    if budget.get("limit_reached_at"):
        return True
    return _has_usage_refusal(budget.get("usage_limit"))


def native_unfinished_calls(test_execution: TestExecution) -> list[CallExecution]:
    """Unstarted calls of a native voice run (refused by usage limit, never billed)."""
    return list(
        CallExecution.no_workspace_objects.filter(
            test_execution=test_execution,
            deleted=False,
            call_metadata__failure_code="usage_exhausted",
        ).order_by("created_at", "id")
    )


def _job_has_policy_endpoint(job: HostedHarnessJob) -> bool:
    metadata = (job.payload or {}).get("metadata")
    return isinstance(metadata, dict) and "policy_endpoint" in metadata


def _job_can_resume(
    test_execution: TestExecution, job: HostedHarnessJob | None
) -> bool:
    """Shared eligibility predicate used by both ``check_resume`` and ``resume_states``."""
    return (
        test_execution.status in SETTLED_RUN_STATUSES
        and job is not None
        and job.state in TERMINAL_JOB_STATES
        and not _job_has_policy_endpoint(job)
    )


def check_resume(
    test_execution: TestExecution, job: HostedHarnessJob | None = _READ_JOB
) -> Resumable | ResumeRefused:
    """Whether a run can resume, the one rule its read and the POST share. Its transport and
    grading have ended, its job reached a terminal state (completed, failed, or canceled),
    it is not an outside-trainer run, and some call was not charged. The job decides, not
    the run: after an in-run re-run the run settles from its calls, so a resume that was
    itself cut short leaves a completed run."""
    if test_execution.status not in SETTLED_RUN_STATUSES:
        return ResumeRefused(
            "rerun_in_progress",
            "this run is still running or grading; resume it once it finishes",
        )
    if job is _READ_JOB:
        job = resumable_job(test_execution)
    if job is None:
        return ResumeRefused("run_not_resumable", "this run cannot be resumed")
    if _job_has_policy_endpoint(job):
        return ResumeRefused(
            "run_not_rerunnable",
            "this run's agent called an outside trainer's model; start a new run instead",
        )
    if job.state not in TERMINAL_JOB_STATES:
        return ResumeRefused(
            "run_not_interrupted",
            "only a finished, stopped, or failed run with unfinished calls can be resumed",
        )
    unfinished, finished_count = _partition_executions(job)
    if not unfinished:
        return ResumeRefused("nothing_to_resume", "every call of this run finished")
    return Resumable(job, unfinished, finished_count)


def check_resume_versions(job: HostedHarnessJob) -> ResumeRefused | None:
    """Refuse a resume whose frozen version pin was soft-deleted."""
    gone = [
        label
        for label, pin in (
            ("agent version", job.agent_version),
            ("environment version", job.environment_version),
            ("scenario suite version", job.suite_version),
            ("assembled bundle", job.assembled_bundle),
        )
        if pin is not None and getattr(pin, "deleted", False)
    ]
    if not gone:
        return None
    return ResumeRefused(
        "resume_version_missing",
        f"this run used a {', '.join(gone)} that is no longer available",
    )


def _run_assembly_key(job: HostedHarnessJob) -> str | None:
    metadata = (job.payload or {}).get("metadata")
    assembly = metadata.get("assembly") if isinstance(metadata, dict) else None
    key = assembly.get("key") if isinstance(assembly, dict) else None
    if isinstance(key, str) and key:
        return key
    if job.assembled_bundle is not None and job.assembled_bundle.assembly_key:
        return str(job.assembled_bundle.assembly_key)
    return None


def _run_contract(job: HostedHarnessJob) -> dict[str, Any]:
    if job.environment_id is None:
        return {}
    environment = (
        HostedHarnessJob.no_workspace_objects.select_related("environment_version")
        .prefetch_related(
            Prefetch(
                "normalized_stage_outputs",
                queryset=HostedHarnessStageOutput.no_workspace_objects.filter(
                    kind="contract", deleted=False
                ),
                to_attr="row_outputs",
            )
        )
        .filter(id=job.environment_id)
        .first()
    )
    if environment is None:
        return {}
    if job.environment_version is not None:
        assembly_key = _run_assembly_key(job)
        if assembly_key is None and job.suite_version is not None:
            from simulate.services.harness_versioning.assembly import pins_bundle_key
            from simulate.services.hosted_harness import load_ids, pin_ids

            _, env_version, suite_version, runtime = load_ids(
                environment, pin_ids(job), credential_blob=False, documents=False
            )
            pins = SimpleNamespace(
                environment_version=env_version,
                suite_version=suite_version,
                runtime=runtime,
            )
            assembly_key = pins_bundle_key(pins)
        contract = version_contract(
            environment, job.environment_version, key=assembly_key
        )
    else:
        contract = version_contract(environment)
    if contract or getattr(environment, "row_outputs", None):
        return contract
    fallback = stage_output(job, "contract")
    return fallback if isinstance(fallback, dict) else {}


def _capability_snapshot_external_tools(job: HostedHarnessJob) -> list[str]:
    snapshot = job.capability_snapshot
    if not isinstance(snapshot, dict):
        return []
    rows = snapshot.get("rows")
    if not isinstance(rows, list):
        return []
    tools: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or row.get("reason_code") != "production_only":
            continue
        targets = row.get("targets")
        if not isinstance(targets, list):
            continue
        for target in targets:
            if (
                isinstance(target, dict)
                and target.get("kind") == "tool"
                and isinstance(target.get("name"), str)
                and target["name"]
            ):
                tools.add(target["name"])
    return sorted(tools)


def external_action_tools(job: HostedHarnessJob) -> list[str]:
    """Tools on this run's environment version flagged as reaching live external systems."""
    tools = {name for name in production_only(_run_contract(job)) if name}
    tools.update(_capability_snapshot_external_tools(job))
    return sorted(tools)


def _pinned_scenario_docs(job: HostedHarnessJob) -> dict[str, dict[str, Any]]:
    suite_version = job.suite_version
    documents = suite_version.documents if suite_version is not None else None
    scenarios = documents.get("scenarios") if isinstance(documents, dict) else None
    if not isinstance(scenarios, list):
        return {}
    docs: dict[str, dict[str, Any]] = {}
    for entry in scenarios:
        if not isinstance(entry, dict):
            continue
        key = scenario_key(entry)
        if key:
            docs.setdefault(key, entry)
    return docs


def _pinned_scenario_names(job: HostedHarnessJob) -> dict[str, str]:
    names: dict[str, str] = {}
    for key, entry in _pinned_scenario_docs(job).items():
        resolved = resolve_human_scenario_name(
            raw_name=entry.get("name") if isinstance(entry.get("name"), str) else None,
            scenario_key=key,
            suite_doc=entry,
        )
        if resolved:
            names[key] = resolved
    return names


def _trial_sort_key(
    execution: HostedHarnessExecution,
) -> tuple[bool, int, str, int, str]:
    source = execution.source_scenario
    return (
        source.number is None,
        source.number if source.number is not None else 0,
        source.scenario_key,
        execution.trial_index,
        execution.execution_key,
    )


def _trial_scenario_name(
    execution: HostedHarnessExecution,
    pinned_names: dict[str, str],
    pinned_docs: dict[str, dict[str, Any]] | None = None,
) -> str:
    source = execution.source_scenario
    linked_scenario = getattr(source, "scenario", None)
    call_execution = getattr(execution, "call_execution", None)
    return resolve_human_scenario_name(
        raw_name=pinned_names.get(source.scenario_key) or source.name,
        scenario_key=source.scenario_key or execution.execution_key,
        fallback_name=None,
        suite_doc=(pinned_docs or {}).get(source.scenario_key),
        scenario_metadata=(
            getattr(linked_scenario, "metadata", None)
            if linked_scenario is not None
            else None
        ),
        call_metadata=(
            getattr(call_execution, "call_metadata", None)
            if call_execution is not None
            else None
        ),
        max_length=512,
    )


def resume_plan(
    test_execution: TestExecution, job: HostedHarnessJob | None = _READ_JOB
) -> ResumePlan | ResumeRefused:
    """The unfinished trials that will restart from their seed on resume, the finished
    count that stays untouched, and any live external-action tools on the environment."""
    check = check_resume(test_execution, job)
    if isinstance(check, ResumeRefused):
        return check
    missing = check_resume_versions(check.job)
    if missing is not None:
        return missing
    pinned_docs = _pinned_scenario_docs(check.job)
    pinned_names = _pinned_scenario_names(check.job)
    ordered = sorted(check.unfinished, key=_trial_sort_key)
    unfinished: list[ResumePlanTrial] = [
        {
            "scenario_key": execution.execution_key,
            "scenario_name": _trial_scenario_name(execution, pinned_names, pinned_docs),
            "trial_index": execution.trial_index,
        }
        for execution in ordered
    ]
    return ResumePlan(
        unfinished=unfinished,
        finished_count=check.finished_count,
        external_action_tools=external_action_tools(check.job),
    )


def _batched_job_execution_counts(
    job_ids: list[Any],
) -> tuple[dict[Any, int], dict[Any, int]]:
    """Total and billable-finished execution counts per job in one query."""
    if not job_ids:
        return {}, {}
    total_ids: dict[Any, set[Any]] = {}
    finished_ids: dict[Any, set[Any]] = {}
    for row in (
        HostedHarnessExecution.no_workspace_objects.filter(job_id__in=job_ids)
        .values(
            "job_id",
            "id",
            "receipt__status",
            "receipt__body__call",
            "receipt__body__failure__domain",
        )
        .order_by()
    ):
        job_id = row["job_id"]
        exec_id = row["id"]
        total_ids.setdefault(job_id, set()).add(exec_id)
        receipt_status = row["receipt__status"]
        if receipt_status is not None and is_billable_receipt(
            receipt_status,
            row["receipt__body__call"],
            _str_or_none(row["receipt__body__failure__domain"]),
        ):
            finished_ids.setdefault(job_id, set()).add(exec_id)
    return (
        {job_id: len(ids) for job_id, ids in total_ids.items()},
        {job_id: len(ids) for job_id, ids in finished_ids.items()},
    )


def resume_states(executions: list[TestExecution]) -> dict[Any, ResumeState]:
    """``resume_state`` of each run, their jobs and execution counts read in constant queries."""
    jobs: dict[Any, HostedHarnessJob] = {}
    for job in _resumable_jobs([execution.id for execution in executions]):
        jobs.setdefault(job.test_execution_id, job)
    terminal_job_ids = [
        run_job.id
        for execution in executions
        if (run_job := jobs.get(execution.id)) is not None
        and _job_can_resume(execution, run_job)
    ]
    totals, finished_counts = _batched_job_execution_counts(terminal_job_ids)
    states: dict[Any, ResumeState] = {}
    for execution in executions:
        run_job = jobs.get(execution.id)
        if run_job is not None and _job_can_resume(execution, run_job):
            history = list((execution.execution_metadata or {}).get(RESUMES) or [])
            total = totals.get(run_job.id, 0)
            finished = finished_counts.get(run_job.id, 0)
            unfinished = total - finished
            states[execution.id] = (
                ResumeState(True, finished, unfinished, history)
                if unfinished > 0
                else ResumeState(False, None, None, history)
            )
        else:
            states[execution.id] = resume_state(execution, run_job)
    return states


def _resolve_job_for_retried_count(
    test_execution: TestExecution,
    job: HostedHarnessJob | None,
) -> HostedHarnessJob | None:
    if isinstance(job, HostedHarnessJob):
        return job
    if job is not _READ_JOB:
        return None
    metadata = test_execution.execution_metadata
    if not isinstance(metadata, dict) or not metadata.get("harness_job_id"):
        return None
    return _run_jobs([test_execution.id]).first()


def resume_state(
    test_execution: TestExecution, job: HostedHarnessJob | None = _READ_JOB
) -> ResumeState:
    """How far a resumable run got, and its resumes. A live run costs no queries here, and
    the counts are read only for a settled terminal job."""
    history = list((test_execution.execution_metadata or {}).get(RESUMES) or [])
    check = check_resume(test_execution, job)
    if isinstance(check, ResumeRefused):
        resolved_job = _resolve_job_for_retried_count(test_execution, job)
        retried_count = compute_retried_count(
            history=history,
            job=resolved_job,
            trial_attempt_numbers=retried_trial_attempt_numbers(resolved_job),
        )
        if (
            job in (_READ_JOB, None)
            and test_execution.status in SETTLED_RUN_STATUSES
            and native_has_usage_refusal(test_execution)
        ):
            unfinished_calls = native_unfinished_calls(test_execution)
            if unfinished_calls:
                total_calls = CallExecution.no_workspace_objects.filter(
                    test_execution=test_execution, deleted=False
                ).count()
                return ResumeState(
                    True,
                    max(0, total_calls - len(unfinished_calls)),
                    len(unfinished_calls),
                    history,
                    retried_count=retried_count,
                )
        return ResumeState(
            False,
            None,
            None,
            history,
            retried_count=retried_count,
        )
    return ResumeState(
        True,
        check.finished_count,
        len(check.unfinished),
        history,
        retried_count=compute_retried_count(
            history=history,
            job=check.job,
            trial_attempt_numbers=retried_trial_attempt_numbers(check.job),
        ),
    )
