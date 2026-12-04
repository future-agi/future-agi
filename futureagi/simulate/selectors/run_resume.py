"""What an interrupted Run left unfinished, and whether it can be resumed."""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, TypedDict, cast

from django.db.models import Prefetch, QuerySet

from simulate.models import (
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessStageOutput,
    TestExecution,
)
from simulate.selectors.environment_documents import version_contract
from simulate.selectors.stage_outputs import stage_output
from simulate.services.harness_tool_reach import production_only
from simulate.services.harness_usage import is_billable_receipt
from simulate.services.scenario_faults import scenario_key

# A Run that ended before every call finished: stopped, over its limit, or lost to a crash.
INTERRUPTED_JOB_STATES = (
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
    return cast(HostedHarnessJob | None, _resumable_jobs([test_execution.id]).first())


# ``check_resume`` reads the run's job itself unless the caller already has it.
_READ_JOB: Any = object()


def check_resume(
    test_execution: TestExecution, job: HostedHarnessJob | None = _READ_JOB
) -> Resumable | ResumeRefused:
    """Whether a run can resume, the one rule its read and the POST share. Its transport and
    grading have ended, its job stopped or failed before every call finished, and some call
    was not charged. The job decides, not the run: after an in-run re-run the run settles
    from its calls, so a resume that was itself cut short leaves a completed run."""
    if test_execution.status not in SETTLED_RUN_STATUSES:
        return ResumeRefused(
            "rerun_in_progress",
            "this run is still running or grading; resume it once it finishes",
        )
    if job is _READ_JOB:
        job = resumable_job(test_execution)
    if job is None:
        return ResumeRefused("run_not_resumable", "this run cannot be resumed")
    if job.state not in INTERRUPTED_JOB_STATES:
        return ResumeRefused(
            "run_not_interrupted",
            "only a run that stopped or failed before it finished can be resumed",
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


def _pinned_scenario_names(job: HostedHarnessJob) -> dict[str, str]:
    suite_version = job.suite_version
    documents = suite_version.documents if suite_version is not None else None
    scenarios = documents.get("scenarios") if isinstance(documents, dict) else None
    if not isinstance(scenarios, list):
        return {}
    names: dict[str, str] = {}
    for entry in scenarios:
        if not isinstance(entry, dict):
            continue
        raw_name = entry.get("name")
        name = raw_name.strip() if isinstance(raw_name, str) else ""
        key = scenario_key(entry)
        if key and name:
            names.setdefault(key, name)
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
    execution: HostedHarnessExecution, pinned_names: dict[str, str]
) -> str:
    source = execution.source_scenario
    candidate = (
        pinned_names.get(source.scenario_key)
        or (source.name or "").strip()
        or source.scenario_key
        or execution.execution_key
    )
    return candidate[:512]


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
    pinned_names = _pinned_scenario_names(check.job)
    ordered = sorted(check.unfinished, key=_trial_sort_key)
    unfinished: list[ResumePlanTrial] = [
        {
            "scenario_key": execution.execution_key,
            "scenario_name": _trial_scenario_name(execution, pinned_names),
            "trial_index": execution.trial_index,
        }
        for execution in ordered
    ]
    return ResumePlan(
        unfinished=unfinished,
        finished_count=check.finished_count,
        external_action_tools=external_action_tools(check.job),
    )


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
        return ResumeState(False, None, None, history)
    return ResumeState(True, check.finished_count, len(check.unfinished), history)
