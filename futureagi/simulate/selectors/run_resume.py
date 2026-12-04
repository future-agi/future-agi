"""What an interrupted Run left unfinished, and whether it can be resumed."""

from dataclasses import dataclass
from typing import Any, Literal

from django.db.models import QuerySet

from simulate.models import (
    CallExecution,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    TestExecution,
)
from simulate.services.harness_usage import (
    NATIVE_RUN_BUDGET_KEY,
    is_billable_receipt,
)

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
# Where a Run's resumes are recorded, on the run itself: the job's payload goes to the sandbox.
RESUMES = "resumes"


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


def _resumable_jobs(execution_ids: list[Any]) -> QuerySet[HostedHarnessJob]:
    return (
        HostedHarnessJob.no_workspace_objects.filter(
            test_execution_id__in=execution_ids,
            environment__isnull=False,
            fix_run__isnull=True,
        )
        .select_related(
            "agent_version", "environment_version", "suite_version", "assembled_bundle"
        )
        .order_by("pk")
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
