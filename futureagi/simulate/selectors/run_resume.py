"""What an interrupted Run left unfinished, and whether it can be resumed."""

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal

from django.db.models import OuterRef, QuerySet, Subquery
from django.db.models.fields.json import KeyTextTransform, KeyTransform

from simulate.constants.hosted_harness import USER_CANCELED
from simulate.constants.run_unfinished import RUN_STATUS_REASONS, UnfinishedReason
from simulate.models import (
    CallExecution,
    HostedHarnessAttempt,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    TestExecution,
)
from simulate.services.harness_usage import (
    NATIVE_RUN_BUDGET_KEY,
    is_billable_receipt,
)
from simulate.services.hosted_harness import PLATFORM_FAILURE_DOMAINS

# A Run that ended before every call finished: stopped, over its limit, or lost to a crash.
INTERRUPTED_JOB_STATES = (
    HostedHarnessJob.State.FAILED,
    HostedHarnessJob.State.CANCELED,
)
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


@dataclass(frozen=True)
class ResumeState:
    resumable: bool
    finished: int | None
    unfinished: int | None
    history: list[dict[str, Any]]


@dataclass(frozen=True)
class Resumable:
    job: HostedHarnessJob
    unfinished: list[HostedHarnessExecution]


@dataclass(frozen=True)
class ResumeRefused:
    code: str
    message: str


def unfinished_executions(job: HostedHarnessJob) -> list[HostedHarnessExecution]:
    """The calls of a Run that did not finish: those it was not charged for. That is no
    result yet, a skipped one, a call that never started, or one the platform's own failure
    ended. Billing reads the same rule, so a resume never runs a call that was charged."""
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
    return [
        execution
        for execution in HostedHarnessExecution.no_workspace_objects.filter(
            job=job
        ).order_by("execution_key")
        if execution.id not in finished
    ]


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


def _job_row_has_usage_refusal(job: dict[str, Any]) -> bool:
    return (
        job.get("limit_reached_at") is not None
        or _str_or_none(job.get("usage_limit_allowed")) == "false"
        or bool(_str_or_none(job.get("usage_limit_error_code")))
    )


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

    jobs_by_id = {row["id"]: row for row in job_rows}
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
                job_row["state"] in INTERRUPTED_JOB_STATES
                or (
                    job_row["state"] in TERMINAL_JOB_STATES
                    and _job_row_has_usage_refusal(job_row)
                )
            ),
        )
    return summaries


def _fallback_status_reason_from_fields(
    recorded_reason: Any,
    native_budget: Any,
) -> UnfinishedReason | None:
    recorded = _RUN_STATUS_REASON_VALUES.get(recorded_reason)  # type: ignore[arg-type]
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
    return _resumable_jobs([test_execution.id]).first()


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


def check_resume(
    test_execution: TestExecution, job: HostedHarnessJob | None = _READ_JOB
) -> Resumable | ResumeRefused:
    """Whether a run can resume, the one rule its read and the POST share. Its transport and
    grading have ended, its job stopped or failed before every call finished (or reached a
    usage limit in any terminal state), and some call was not charged. The job decides, not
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
    stopped_by_limit = job_has_usage_refusal(job)
    if job.state not in INTERRUPTED_JOB_STATES and not (
        job.state in TERMINAL_JOB_STATES and stopped_by_limit
    ):
        return ResumeRefused(
            "run_not_interrupted",
            "only a run that stopped or failed before it finished can be resumed",
        )
    unfinished = unfinished_executions(job)
    if not unfinished:
        return ResumeRefused("nothing_to_resume", "every call of this run finished")
    return Resumable(job, unfinished)


def resume_states(executions: list[TestExecution]) -> dict[Any, ResumeState]:
    """``resume_state`` of each run, their jobs read in one query."""
    jobs: dict[Any, HostedHarnessJob] = {}
    for job in _resumable_jobs([execution.id for execution in executions]):
        jobs.setdefault(job.test_execution_id, job)
    return {
        execution.id: resume_state(execution, jobs.get(execution.id))
        for execution in executions
    }


def resume_state(
    test_execution: TestExecution, job: HostedHarnessJob | None = _READ_JOB
) -> ResumeState:
    """How far a resumable run got, and its resumes. A live run costs no queries here, and
    the counts are read only for a job that stopped or failed."""
    history = list((test_execution.execution_metadata or {}).get(RESUMES) or [])
    check = check_resume(test_execution, job)
    if isinstance(check, ResumeRefused):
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
                )
        return ResumeState(False, None, None, history)
    total = HostedHarnessExecution.no_workspace_objects.filter(job=check.job).count()
    unfinished = len(check.unfinished)
    return ResumeState(True, total - unfinished, unfinished, history)
