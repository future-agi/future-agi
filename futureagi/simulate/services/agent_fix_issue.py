"""Run Epoch from an Error Feed issue, from the issue's traces to a running epoch.

A job imports a sample of the issue's traces as evidence for one environment, and the
builder drafts them into scenarios. A person reviews the drafts. Run Epoch adds the kept
ones to the environment's suite and runs its current version on them (the baseline).
Once the baseline finishes, AgentFixIssueWorkflow launches the epoch from it with the
launch's own rules, and a refusal becomes the job's ending.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

import structlog
from django.conf import settings
from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone

from simulate.models import (
    AgentFixIssueJob,
    AgentFixRun,
    EvidenceImport,
    EvidenceImportCase,
    HarnessSuiteMember,
    HostedHarnessJob,
)
from simulate.pydantic_schemas.agent_fix import (
    mark_budget_in_usd_credits,
    stored_budget_in_usd_credits,
    variations_per_case_for,
)
from simulate.pydantic_schemas.agent_fix_issue import (
    IssueJobEnding,
    IssueJobPhase,
    IssueLaunch,
    SamplePick,
)
from simulate.selectors.agent_fix import (
    FINISHED_RUN_STATES,
    default_max_minutes,
    environment_variations_blocker,
    fewest_failing_cases,
    org_epoch_admission_blocker,
    scenario_results,
)
from simulate.selectors.agent_fix_issue import (
    OPEN_ELSEWHERE,
    can_open,
    environment_blocker,
    import_open_job,
    issue_job_phase,
    issue_rca,
    issue_scenarios,
    issue_scenarios_max,
    jobs_of_epochs,
    live_issue,
    measuring_job,
    member_units,
    members_of,
    open_job,
    pick_reasons,
    runnable_cases,
)
from simulate.selectors.evidence_import import (
    MAX_SOURCES,
    OPEN_CASE_STATUSES,
    SessionTraces,
    import_evidence,
)
from simulate.services.agent_epoch_constraints import (
    agent_for_environment,
    enforce_agent_epoch_constraints,
    read_epoch_constraints,
)
from simulate.services.agent_fix_agents import agent_kind
from simulate.services.agent_fix_engine import dispatch_run
from simulate.services.agent_fix_notify import notify_issue_job_ended
from simulate.services.agent_fix_runs import (
    all_in_test_split,
    launch_fix_run,
    locked_test_keys,
    require_variation_room,
)
from simulate.services.agent_fix_tree import (
    TreeCheck,
    baseline_tree,
    check_tree,
    run_tree,
)
from simulate.services.evidence_drafts import start_drafting
from simulate.services.evidence_import import (
    RepeatReads,
    add_to_suite,
    create_evidence_import,
    discard_evidence_import,
    discard_open_cases,
    lock_import_environment,
    read_promotion_candidates,
    read_repeat_candidates,
    redraft_stale_cases,
    require_import_production_scenarios_allowed,
    sources_awaiting_review,
)
from simulate.services.harness_agent_versions import advisory_xact_lock
from simulate.services.harness_usage import (
    require_agent_fix_usage,
    require_harness_authoring,
    require_harness_call_usage,
    usage_limit_error,
)
from simulate.services.hosted_harness import (
    DELETE_CANCEL_REASON,
    HostedHarnessError,
    create_selected_harness_run,
    request_cancellation,
)
from simulate.services.hosted_harness_gateway import HostedHarnessGateway
from simulate.temporal.client import (
    cancel_hosted_harness_gateway_workflow,
    start_agent_fix_issue_workflow,
)
from simulate.utils.websocket_notifications import schedule_issue_epoch_update
from tracer.models.trace_error_analysis import TraceErrorGroup

logger = structlog.get_logger(__name__)

# The Run Epoch refusal after which the job cannot go on: its drafts were made on an
# environment that changed since, and they cannot be drafted again in the same import.
STALE_DRAFTS = "evidence_draft_stale"
_ENDS_THE_JOB = frozenset({STALE_DRAFTS})
# How long a job may take from its baseline's start to its epoch's, whatever holds it
# up: the run itself, or a launch that keeps failing in a way a later look might outlive.
_BASELINE_PATIENCE = timedelta(hours=12)
STOPPED = IssueJobEnding(code="stopped", message="Stopped")
_IN_REVIEW = (
    "Another import in this environment is still drafting or reviewing some"
    " of these traces. Swap them for others."
)


def _refused(
    code: str, message: str, status_code: int = 409, **details: Any
) -> HostedHarnessError:
    return HostedHarnessError(
        code, message, status_code=status_code, details=details or None
    )


def create_issue_job(
    issue: TraceErrorGroup,
    *,
    environment: HostedHarnessJob,
    environments: QuerySet[HostedHarnessJob],
    member_ids: list[str],
    user: Any,
    endpoint_base_url: str,
    diagnosis_override: str | None = None,
    traces: SessionTraces | None = None,
) -> AgentFixIssueJob:
    """Start an epoch from ``issue`` on ``environment``: import ``member_ids`` (the
    plan's picks, after any swap) as evidence and ask the builder to draft them.

    Refused while the issue holds an open job, and while a pick repeats a source
    another import of the environment still drafts or reviews: its repeat could not
    join the suite, so it is named for a swap. Nothing is kept of a refused start."""
    if not member_ids or len(member_ids) > MAX_SOURCES:
        raise _refused(
            "issue_epoch_picks",
            f"Pick between 1 and {MAX_SOURCES} traces of the issue.",
            status_code=400,
        )
    if len(set(member_ids)) != len(member_ids):
        raise _refused(
            "issue_epoch_picks", "Each trace may be picked once.", status_code=400
        )
    if blocked := environment_blocker(environment):
        raise blocked
    members = members_of(issue, member_ids)
    if strangers := [one for one in member_ids if one not in members]:
        raise _refused(
            "issue_epoch_not_member",
            "Some picks are not traces of this issue.",
            status_code=400,
            member_ids=strangers,
        )
    units = member_units(issue, member_ids)
    if gone := [one for one in member_ids if one not in units]:
        raise _refused(
            "issue_epoch_member_gone",
            "Observe no longer keeps some of the picked traces. Swap them for others.",
            status_code=400,
            member_ids=gone,
        )
    if len({units[one][0] for one in member_ids}) > 1:
        raise _refused(
            "issue_epoch_mixed_units",
            "The picked traces are recorded in different ways. Pick traces of one kind.",
            status_code=400,
        )
    sources = [units[one][1] for one in member_ids]
    if len(set(sources)) != len(sources):
        raise _refused(
            "issue_epoch_same_session",
            "Two picks are traces of one session. Keep one of them.",
            status_code=400,
        )
    unit = units[member_ids[0]][0]
    reasons = pick_reasons(issue, member_ids)
    sample = [
        SamplePick(
            member_id=one,
            unit=units[one][0],
            source_id=units[one][1],
            reason=reasons[one],
            started_at=units[one][2],
        ).model_dump(mode="json")
        for one in member_ids
    ]
    member_of_source = dict(zip(sources, member_ids, strict=True))
    with transaction.atomic():
        # One open job per issue, without locking the feed's own rows: grouping
        # locks those, and an epoch must never hold it up.
        advisory_xact_lock(f"agent-fix-issue:{issue.id}")
        if (held := open_job(issue)) is not None:
            if not can_open(held, environments):
                raise _refused("issue_epoch_open", OPEN_ELSEWHERE)
            raise _refused(
                "issue_epoch_open",
                "This issue already has an epoch in progress. Open it.",
                job_id=str(held.id),
            )
        # Lock order is issue advisory -> sorted source advisories -> environment row.
        # No path may request a source advisory lock while holding the environment
        # row lock.
        for source in sorted(sources):
            advisory_xact_lock(
                f"issue-epoch-source:{environment.pk}:{issue.project_id}:{unit}:{source}"
            )

        def refuse_reviewed(environment):
            if in_review := sources_awaiting_review(
                environment, project=issue.project, source_kind=unit, source_ids=sources
            ):
                raise _refused(
                    "issue_epoch_picks_in_review",
                    _IN_REVIEW,
                    member_ids=[
                        member_of_source[one] for one in sources if one in in_review
                    ],
                )

        refuse_reviewed(environment)
        if traces is not None:
            session_unit = EvidenceImport.SourceKind.SESSION.value
            traces.preload(
                project_id=issue.project_id,
                sessions=sources if unit == session_unit else (),
                traces=sources if unit != session_unit else (),
            )
        evidence = import_evidence(issue.project, unit, sources)
        # What the picks' repeats hold is read now too: the import tells a repeat
        # from a changed source with it, and must read nothing under the row lock.
        repeat_reads = read_repeat_candidates(
            environment.id,
            keys=[(unit, issue.project_id, one) for one in sources],
            evidence=evidence,
        )
        # Other imports need not take the pick reservation. Recheck on the fresh,
        # locked environment before an import can retire another's waiting case.
        # A refusal here, or below for a pick that repeats another import's
        # conversation, is a 409 a retry can clear: the import it names may be
        # discarded or added right after. Epochs that pick one source are ordered
        # by its advisory lock; epochs of different issues that overlap only by
        # conversation are not, so the later one is refused under the row lock.
        # Accepted: clients retry, and the refusal names the picks.
        environment = lock_import_environment(environment.id)
        refuse_reviewed(environment)
        evidence_import, _evidence = create_evidence_import(
            environment=environment,
            project=issue.project,
            source_kind=unit,
            source_ids=sources,
            user=user,
            source_issue=issue,
            traces=traces,
            evidence=evidence,
            repeat_reads=repeat_reads,
        )
        cases = list(evidence_import.cases.select_related("duplicate_of"))
        # A pick that repeats another pick is drafted once, as that pick; one that
        # repeats another import's conversation waits on that import's review.
        if waiting := [
            member_of_source[case.source_id]
            for case in cases
            if case.status == EvidenceImportCase.Status.DUPLICATE
            and case.duplicate_of is not None
            and case.duplicate_of.evidence_import_id != evidence_import.id
            and case.duplicate_of.status != EvidenceImportCase.Status.ADDED
        ]:
            raise _refused(
                "issue_epoch_picks_in_review", _IN_REVIEW, member_ids=waiting
            )
        pending = [
            str(case.id)
            for case in cases
            if case.status == EvidenceImportCase.Status.PENDING
        ]
        if not pending and not any(
            case.status == EvidenceImportCase.Status.DUPLICATE for case in cases
        ):
            raise _refused(
                "issue_epoch_nothing_readable",
                "None of the picked traces could be read. Swap them for others.",
                status_code=422,
            )
        clean_override = (diagnosis_override or "").strip() or None
        job = AgentFixIssueJob.no_workspace_objects.create(
            organization_id=environment.organization_id,
            workspace_id=environment.workspace_id,
            environment=environment,
            evidence_import=evidence_import,
            sample=sample,
            launch={"diagnosis_override": clean_override} if clean_override else None,
            created_by=user,
        )
        schedule_issue_epoch_update(job)
        if pending:
            start_drafting(
                evidence_import,
                pending,
                endpoint_base_url=endpoint_base_url,
                user=user,
                shows=dict.fromkeys(pending, "failure"),
            )
    logger.info(
        "agent_fix_issue_job_created",
        job=str(job.id),
        issue=str(issue.id),
        environment=str(environment.id),
        picks=len(member_ids),
        drafting=len(pending),
    )
    return job


def _active_epoch_refusal(environment: HostedHarnessJob) -> HostedHarnessError | None:
    """Why a baseline may not start on the environment now: an epoch runs there, or
    another issue's baseline does. Each names its issue when it has one."""
    active = AgentFixRun.no_workspace_objects.filter(
        environment=environment, state__in=AgentFixRun.ACTIVE_STATES
    ).first()
    if active is not None:
        job = jobs_of_epochs([active]).get(active.id)
        issue = live_issue(job.evidence_import.source_issue) if job else None
        return _refused(
            "fix_run_active",
            (
                f"An epoch from {issue.cluster_id} is already running in this"
                " environment. Open it, or wait for it to finish."
                if issue is not None
                else "An epoch is already running in this environment. Open it, or"
                " wait for it to finish."
            ),
            fix_run_id=str(active.id),
        )
    if (measuring := measuring_job(environment)) is not None:
        issue = live_issue(measuring.evidence_import.source_issue)
        if issue is None:
            # An import's epoch, or a gone issue's: no page to link.
            return _refused(
                "issue_epoch_measuring",
                "An epoch is starting in this environment. Wait for it to start.",
                job_id=str(measuring.id),
            )
        return _refused(
            "issue_epoch_measuring",
            f"An epoch from {issue.cluster_id} is starting in this environment. Wait"
            " for it, or open it.",
            job_id=str(measuring.id),
            # Its issue's page shows it.
            cluster_id=issue.cluster_id,
        )
    return None


def _launch_cases(
    environment: HostedHarnessJob,
    evidence_import: EvidenceImport,
    case_ids: list[str],
    launch: IssueLaunch,
) -> tuple[list[EvidenceImportCase], list[str]]:
    """Check the local launch rules and return the drafts to add and keys to run."""
    cases = _kept_cases(evidence_import, {str(case_id) for case_id in case_ids})
    added = [case for case in cases if case.status == EvidenceImportCase.Status.DRAFTED]
    # A kept repeat runs as the scenario its original was added as.
    keys = list(
        dict.fromkeys(
            case.scenario_key
            if case.status == EvidenceImportCase.Status.DRAFTED
            else (case.duplicate_of or case).scenario_key
            for case in cases
        )
    )
    # The epoch's targets are the baseline's scenarios that fail: never more than these.
    if len(keys) < (fewest := fewest_failing_cases()):
        raise _refused(
            "fix_targets_too_few",
            f"Keep at least {fewest} scenarios: an epoch starts from that many failing"
            " ones.",
            status_code=422,
        )
    if blocked := environment_blocker(environment):
        raise blocked
    kind = agent_kind(environment)
    if refused := sorted(set(launch.surfaces) - kind.surfaces):
        raise _refused(
            "fix_surface_not_allowed",
            f"an epoch cannot change this agent's {', '.join(refused)}",
            status_code=422,
        )
    enforce_agent_epoch_constraints(
        agent_for_environment(environment),
        surfaces=launch.surfaces,
        locked_paths=launch.locked_paths,
        allowed_models=launch.allowed_models,
    )
    if blocked := _active_epoch_refusal(environment):
        raise blocked
    # Drafts are made from failures, so the epoch writes variations of what fails
    # unless at least the floor of scenarios fail. Which do is known only after the
    # baseline, so the variations' checks run on the most there can be.
    if blocked := environment_variations_blocker(environment):
        raise blocked
    held = len(issue_scenarios(environment))
    limit = issue_scenarios_max()
    issue_added = len(added) if evidence_import.source_issue_id else 0
    if held + issue_added > limit:
        raise _refused(
            "issue_scenarios_limit",
            f"This environment holds {held} scenarios from Error Feed issues, and it"
            f" may hold {limit}. Remove older ones from its scenarios, then Run Epoch.",
            held=held,
            limit=limit,
        )
    suite = HarnessSuiteMember.no_workspace_objects.filter(
        suite_version_id=environment.suite_version_id
    ).count()
    for failing_count in _variation_case_counts(len(keys)):
        require_variation_room(suite + len(added), failing_count)
    return added, keys


def _launch_environment(environment_id: Any, *, lock: bool) -> HostedHarnessJob:
    environments = HostedHarnessJob.no_workspace_objects.select_related(
        "environment_version", "suite_version"
    )
    if lock:
        environments = environments.select_for_update(of=("self",))
    environment = environments.filter(id=environment_id).first()
    if environment is None or environment.cancel_reason == DELETE_CANCEL_REASON:
        raise _refused(
            "environment_not_found", "Environment not found", status_code=404
        )
    return environment


def _check_baseline_tree(
    evidence_import: EvidenceImport, case_ids: list[str], launch: IssueLaunch
) -> TreeCheck:
    environment = _launch_environment(evidence_import.environment_id, lock=False)
    _launch_cases(environment, evidence_import, case_ids, launch)
    return check_tree(baseline_tree(environment))


def _variation_case_counts(scenarios: int) -> range:
    """Failing case counts from ``scenarios`` that would launch and write variations."""
    upper = min(scenarios, settings.AGENT_FIX_MIN_FAILING_CASES - 1)
    return range(fewest_failing_cases(), upper + 1)


def _not_in_review() -> HostedHarnessError:
    return _refused(
        "issue_epoch_not_in_review",
        "Run Epoch goes on from drafted scenarios that wait for review.",
    )


def _require_review(job: AgentFixIssueJob) -> None:
    if issue_job_phase(job) != IssueJobPhase.REVIEW:
        raise _not_in_review()


def _run_request_fingerprint(
    case_ids: list[str], launch: IssueLaunch
) -> dict[str, Any]:
    return {
        "case_ids": sorted({str(one) for one in case_ids}),
        "launch": launch.model_dump(mode="json"),
    }


def _idempotent_repeat(
    locked: AgentFixIssueJob, *, case_ids: list[str], launch: IssueLaunch
) -> AgentFixIssueJob | None:
    """Return ``locked`` when an identical retry arrives while the job is already
    accepted (measuring) or launched; otherwise ``None``."""
    phase = issue_job_phase(locked)
    if phase not in (IssueJobPhase.MEASURING, IssueJobPhase.LAUNCHED):
        return None
    if locked.baseline_run_id is None:
        return None
    stored = (
        locked.launch.get("_run_request") if isinstance(locked.launch, dict) else None
    )
    if stored != _run_request_fingerprint(case_ids, launch):
        return None
    return locked


def _kept_cases(
    evidence_import: EvidenceImport, wanted: set[str]
) -> list[EvidenceImportCase]:
    """The cases kept for the epoch; refused unless each one asked for is a case of
    the import that can run."""
    cases = list(
        runnable_cases(evidence_import)
        .filter(id__in=wanted)
        .select_related("duplicate_of")
        .order_by("position")
    )
    if not wanted or len(cases) != len(wanted):
        raise _refused(
            "evidence_case_not_drafted",
            "Only this epoch's drafted scenarios can be kept.",
        )
    return cases


def run_issue_job(
    job: AgentFixIssueJob, *, case_ids: list[str], launch: IssueLaunch, user: Any
) -> AgentFixIssueJob:
    """Run Epoch after the review: add the kept drafts to the environment's suite and
    start the current version's run on the kept scenarios. Every refusal leaves the
    suite as it was. One the job cannot get past (its drafts went stale) also ends it."""
    # Reject a blocked or ended job before reading the repository; an already
    # accepted or launched job is rechecked under its lock so an identical retry
    # returns the existing job without re-running side effects.
    phase = issue_job_phase(job)
    if phase in (IssueJobPhase.MEASURING, IssueJobPhase.LAUNCHED):
        with transaction.atomic():
            locked = (
                AgentFixIssueJob.no_workspace_objects.select_for_update(of=("self",))
                .select_related("evidence_import")
                .get(id=job.id)
            )
            if repeated := _idempotent_repeat(locked, case_ids=case_ids, launch=launch):
                return repeated
            raise _not_in_review()
    _require_review(job)
    try:
        tree_check = _check_baseline_tree(job.evidence_import, case_ids, launch)
        promotion_reads = read_promotion_candidates(
            job.evidence_import, open_only=True, exclude_case_ids=case_ids
        )
        return _run(
            job,
            case_ids=case_ids,
            launch=launch,
            user=user,
            tree_check=tree_check,
            promotion_reads=promotion_reads,
        )
    except HostedHarnessError as exc:
        if exc.code in _ENDS_THE_JOB and _end(
            job.id, IssueJobEnding(code=exc.code, message=exc.message)
        ):
            # Its drafts can go no further, so they hold back no later import.
            discard_open_cases(job.evidence_import)
        raise


DRAFTING_BUSY = "Wait for drafting to finish, or stop it, then Run Epoch."


def _drafting_blocker(evidence_import: EvidenceImport) -> HostedHarnessError | None:
    if (
        evidence_import.drafting_job_id is not None
        or evidence_import.cases.filter(
            status=EvidenceImportCase.Status.QUEUED
        ).exists()
    ):
        return _refused("evidence_drafting_busy", DRAFTING_BUSY)
    return None


def _production_scenarios_blocker(
    evidence_import: EvidenceImport,
) -> HostedHarnessError | None:
    try:
        require_import_production_scenarios_allowed(evidence_import)
    except HostedHarnessError as exc:
        return exc
    return None


def _import_refusal(evidence_import: EvidenceImport) -> HostedHarnessError | None:
    """What refuses Run Epoch from an import before its job exists, in order."""
    if blocked := _production_scenarios_blocker(evidence_import):
        return blocked
    if blocked := _drafting_blocker(evidence_import):
        return blocked
    if import_open_job(evidence_import) is not None:
        return _refused(
            "evidence_import_in_epoch",
            "Run Epoch already started from this import.",
        )
    return _nothing_to_run(evidence_import)


def import_epoch_blocker(evidence_import: EvidenceImport) -> HostedHarnessError | None:
    """Why Run Epoch cannot start from an import's review now; None when it can.
    Read from the database only, as the review polls it."""
    return (
        _production_scenarios_blocker(evidence_import)
        or _drafting_blocker(evidence_import)
        or environment_blocker(evidence_import.environment)
        or _active_epoch_refusal(evidence_import.environment)
        or _nothing_to_run(evidence_import)
    )


def _nothing_to_run(evidence_import: EvidenceImport) -> HostedHarnessError | None:
    """Run Epoch's refusal when the import holds no case it can run and none still
    to draft or review: an Epoch added the cases it kept and discarded the rest,
    or every case was left out. The next step is more evidence."""
    if (
        runnable_cases(evidence_import).exists()
        or evidence_import.cases.filter(status__in=OPEN_CASE_STATUSES).exists()
    ):
        return None
    return _refused(
        "evidence_nothing_to_run",
        f"Nothing in this import is left to run. {_next_step(evidence_import)}",
    )


def run_import_epoch(
    evidence_import: EvidenceImport,
    *,
    case_ids: list[str],
    launch: IssueLaunch,
    user: Any,
) -> AgentFixIssueJob:
    """Run Epoch from any import's review, as from an Error Feed issue's: a job of
    the import adds the kept drafts, discards every other case and runs the
    current version on the kept scenarios, and the epoch starts from that run.
    Refused while a batch drafts or waits. A refusal keeps no job, so Run Epoch
    can be asked again; drafts made on an environment that changed since wait to
    be drafted again, and every other case stays."""
    # Reject a blocked import before reading the repository; recheck under the lock.
    fresh = (
        EvidenceImport.no_workspace_objects.select_related(
            "environment__workspace", "project"
        )
        .filter(id=evidence_import.id)
        .first()
    )
    if blocked := _import_refusal(fresh or evidence_import):
        raise blocked
    # A new job waits for review only while a case can run.
    if not runnable_cases(evidence_import).exists():
        raise _not_in_review()
    tree_check = _check_baseline_tree(evidence_import, case_ids, launch)
    promotion_reads = read_promotion_candidates(
        evidence_import, open_only=True, exclude_case_ids=case_ids
    )
    try:
        with transaction.atomic():
            # The environment, then the import, then the job: start_next_batch
            # takes the first two in this order.
            lock_import_environment(evidence_import.environment_id)
            locked = (
                EvidenceImport.no_workspace_objects.select_for_update(of=("self",))
                .select_related("environment__workspace", "project")
                .get(id=evidence_import.id)
            )
            if blocked := _import_refusal(locked):
                raise blocked
            job = AgentFixIssueJob.no_workspace_objects.create(
                organization_id=locked.organization_id,
                workspace_id=locked.workspace_id,
                environment_id=locked.environment_id,
                evidence_import=locked,
                # No sample: the person picked the sources themselves.
                sample=[],
                created_by=user,
            )
            return _run(
                job,
                case_ids=case_ids,
                launch=launch,
                user=user,
                tree_check=tree_check,
                promotion_reads=promotion_reads,
            )
    except HostedHarnessError as exc:
        if exc.code == STALE_DRAFTS:
            redraft_stale_cases(evidence_import)
        raise


def _run(
    job: AgentFixIssueJob,
    *,
    case_ids: list[str],
    launch: IssueLaunch,
    user: Any,
    tree_check: TreeCheck,
    promotion_reads: RepeatReads,
) -> AgentFixIssueJob:
    request_fingerprint = _run_request_fingerprint(case_ids, launch)
    with transaction.atomic():
        # The job, then the environment, in the order advance_issue_job takes them
        # when it launches: adding to the suite and starting a run take it too.
        locked = (
            AgentFixIssueJob.no_workspace_objects.select_for_update(of=("self",))
            .select_related("evidence_import")
            .get(id=job.id)
        )
        if repeated := _idempotent_repeat(locked, case_ids=case_ids, launch=launch):
            return repeated
        environment = _launch_environment(locked.environment_id, lock=True)
        _require_review(locked)
        from simulate.services.harness_provider import _refuse_paused_run

        # Before the suite changes: the baseline run it starts would be refused too.
        _refuse_paused_run(environment)
        added, keys = _launch_cases(
            environment, locked.evidence_import, case_ids, launch
        )
        organization_id = str(environment.organization_id)
        require_agent_fix_usage(organization_id)
        require_harness_call_usage(environment)
        # Writing the variations is a builder turn, billed as authoring.
        require_harness_authoring(organization_id)
        if blocked := tree_check.blocker(baseline_tree(environment)):
            raise blocked
        if blocked := org_epoch_admission_blocker(
            environment.organization_id,
            requested_budget_usd=Decimal(launch.budget_credits),
            consume_rate=False,
        ):
            raise blocked
        if added:
            add_to_suite(
                locked.evidence_import,
                [str(case.id) for case in added],
                expected={},
                idempotency_key=f"issue-epoch-{locked.id}",
                user=user,
                for_agent_fix=True,
            )
        # The drafts the person did not keep are discarded, so they hold back no
        # later import of their sources.
        discard_open_cases(locked.evidence_import, promotion_reads=promotion_reads)
        environment.refresh_from_db()
        run, _created = create_selected_harness_run(
            environment,
            scenario_keys=keys,
            trials=1,
            idempotency_key=f"issue-epoch:{locked.id}:baseline",
            for_agent_fix=True,
            apply_policy=True,
        )
        # A build can stamp a runtime while we hold only the environment lock.
        # Roll back rather than dispatch a baseline on a different commit.
        if blocked := tree_check.blocker(run_tree(run)):
            raise blocked
        if launch.max_minutes is None:
            constraints = read_epoch_constraints(agent_for_environment(environment))
            if constraints.max_minutes is not None:
                resolved_minutes = constraints.max_minutes
            else:
                suite = HarnessSuiteMember.no_workspace_objects.filter(
                    suite_version_id=environment.suite_version_id
                ).count()
                floor = settings.AGENT_FIX_MIN_FAILING_CASES
                # Every scenario of the suite is the epoch's to check, with variations of
                # whichever failing count below the floor would add the most variations.
                variations = max(
                    (
                        failing_count * variations_per_case_for(failing_count, floor)
                        for failing_count in _variation_case_counts(len(keys))
                    ),
                    default=0,
                )
                resolved_minutes = default_max_minutes(suite + variations)
            launch = launch.model_copy(update={"max_minutes": resolved_minutes})
        if launch.diagnosis_override is None:
            override = (
                str(locked.launch.get("diagnosis_override") or "").strip() or None
                if isinstance(locked.launch, dict)
                else None
            )
        else:
            # An explicit blank string clears a Step-1 diagnosis override.
            override = launch.diagnosis_override.strip() or None
        launch = launch.model_copy(update={"diagnosis_override": override})
        stored_launch = mark_budget_in_usd_credits(launch.model_dump(mode="json"))
        stored_launch["_run_request"] = request_fingerprint
        locked.launch = stored_launch
        locked.baseline_run = run
        locked.save(update_fields=["launch", "baseline_run", "updated_at"])
        schedule_issue_epoch_update(locked)
        job_id = str(locked.id)
        transaction.on_commit(lambda: dispatch_run(run))
        transaction.on_commit(lambda: _start_workflow(job_id))
    logger.info(
        "agent_fix_issue_job_measuring",
        job=job_id,
        run=str(run.id),
        added=len(added),
        scenarios=len(keys),
    )
    return locked


def _again(job: AgentFixIssueJob) -> str:
    """What to do once the job ended after Run Epoch discarded the drafts it did not
    keep: an import has none left to run, but its tests are in the environment; an
    issue starts again."""
    return _next_step(job.evidence_import)


def _next_step(evidence_import: EvidenceImport) -> str:
    if evidence_import.source_issue_id:
        return "Run Epoch again."
    return (
        "Run the environment's tests, then run Epoch from that run, or import more "
        "evidence."
    )


def _start_workflow(job_id: str) -> None:
    """Start the job's workflow; a job whose workflow cannot start ends at once, so its
    baseline never holds the environment with nobody to launch from it."""
    try:
        start_agent_fix_issue_workflow(job_id)
    except Exception:
        logger.exception("agent_fix_issue_workflow_start_failed", job=job_id)
        job = AgentFixIssueJob.no_workspace_objects.select_related(
            "evidence_import"
        ).get(id=job_id)
        stopped = _end(
            job_id,
            IssueJobEnding(
                code="issue_epoch_dispatch_failed",
                message=f"The epoch could not be scheduled. {_again(job)}",
            ),
        )
        if stopped is not None and stopped.baseline_run is not None:
            _cancel_run(stopped.baseline_run)


def advance_issue_job(job_id: str) -> bool:
    """One look at a job whose baseline runs. Once the run finishes, the epoch is
    launched from it, on the kept scenarios that failed, with those that passed kept
    passing; a refusal ends the job with its reason. True once the job needs no more
    looks. Raises only what a later look can outlive."""
    # The gateway may have resolved a commit not known before the baseline.
    # Read its listing/archive without holding the lock that serializes launch and Stop.
    completed = (
        AgentFixIssueJob.no_workspace_objects.filter(
            id=job_id,
            ending__isnull=True,
            fix_run__isnull=True,
            baseline_run__state=HostedHarnessJob.State.COMPLETED,
            baseline_run__created_at__gte=timezone.now() - _BASELINE_PATIENCE,
        )
        .select_related("baseline_run")
        .only(
            "baseline_run__organization_id",
            "baseline_run__workspace_id",
            "baseline_run__payload",
        )
        .first()
    )
    if completed is None or completed.baseline_run is None:
        tree_check = None
    else:
        tree_check = check_tree(run_tree(completed.baseline_run))
    with transaction.atomic():
        try:
            job = (
                AgentFixIssueJob.no_workspace_objects.select_for_update(of=("self",))
                .select_related("baseline_run", "created_by")
                .get(id=job_id)
            )
        except AgentFixIssueJob.DoesNotExist:
            logger.info("agent_fix_issue_job_missing", job=job_id)
            return True
        if job.ending or job.fix_run_id is not None:
            return True
        run = job.baseline_run
        if run is None:
            _set_ending(job, _baseline_failed(job))
            return True
        # Checked before anything else, so nothing a look raises keeps the job going.
        if timezone.now() - run.created_at > _BASELINE_PATIENCE:
            _set_ending(
                job,
                IssueJobEnding(
                    code="issue_epoch_timed_out",
                    message=f"The epoch did not start in time. {_again(job)}",
                ),
            )
            if run.state not in FINISHED_RUN_STATES:
                transaction.on_commit(lambda: _cancel_run(run))
            return True
        if run.state not in FINISHED_RUN_STATES:
            return False
        ran = scenario_results(run)
        # A run that ended without judging a scenario says nothing about the issue.
        if run.state != HostedHarnessJob.State.COMPLETED or all(
            one.passed is None for one in ran
        ):
            _set_ending(job, _baseline_failed(job))
            return True
        if tree_check is None:
            # Finished since the unlocked read. Check its tree on the next look.
            return False
        stored_launch = job.launch
        if isinstance(stored_launch, dict):
            stored_launch = stored_budget_in_usd_credits(stored_launch)
        launch = IssueLaunch.model_validate(stored_launch)
        # A test-split case is never must-pass: the search would learn from it.
        test = locked_test_keys(run)
        # The issue's last root-cause analysis, as the feed shows the issue now.
        rca = issue_rca(live_issue(job.evidence_import.source_issue))
        try:
            fix_run = launch_fix_run(
                run,
                target_scenario_keys=[one.key for one in ran if one.failing_sub_goals],
                protected_scenario_keys=[
                    one.key for one in ran if one.passed and one.key not in test
                ],
                surfaces=launch.surfaces,
                locked_paths=launch.locked_paths,
                budget_usd=float(launch.budget_credits),
                max_minutes=launch.max_minutes,
                user=job.created_by,
                allowed_models=launch.allowed_models,
                reply_latency_margin_pct=launch.reply_latency_margin_pct,
                cost_margin_pct=launch.cost_margin_pct,
                cost_limit_usd=launch.cost_limit_usd,
                diagnosis_override=launch.diagnosis_override,
                notify_user_ids=launch.notify_user_ids,
                rca_synthesis=rca["synthesis"],
                tree_check=tree_check,
                proposer_model=launch.proposer_model,
            )
        except Exception as exc:
            # A plan limit is a refusal like any other, not an outage to retry.
            refusal = (
                exc if isinstance(exc, HostedHarnessError) else usage_limit_error(exc)
            )
            if refusal is None or refusal.retryable:
                raise
            if refusal.code == "fix_targets_all_test" and refusal.details:
                # Nobody picked these cases, so there are no others to pick.
                refusal = all_in_test_split(refusal.details["cases"], picked=False)
            _set_ending(job, IssueJobEnding(code=refusal.code, message=refusal.message))
            return True
        job.fix_run = fix_run
        job.save(update_fields=["fix_run", "updated_at"])
        schedule_issue_epoch_update(job)
    logger.info("agent_fix_issue_job_launched", job=job_id, fix_run=str(fix_run.id))
    return True


def _baseline_failed(job: AgentFixIssueJob) -> IssueJobEnding:
    return IssueJobEnding(
        code="issue_epoch_baseline_failed",
        message=f"The run on today's version did not finish. {_again(job)}",
    )


def _set_ending(job: AgentFixIssueJob, ending: IssueJobEnding) -> None:
    job.ending = ending.model_dump()
    job.save(update_fields=["ending", "updated_at"])
    schedule_issue_epoch_update(job)
    job_id = job.id
    transaction.on_commit(lambda: notify_issue_job_ended(job_id))
    logger.info("agent_fix_issue_job_ended", job=str(job.id), code=ending.code)


def _end(job_id: Any, ending: IssueJobEnding) -> AgentFixIssueJob | None:
    """End a job that has not launched an epoch, once; None when it had."""
    with transaction.atomic():
        job = (
            AgentFixIssueJob.no_workspace_objects.select_for_update(of=("self",))
            .select_related("baseline_run")
            .get(id=job_id)
        )
        if job.ending or job.fix_run_id is not None:
            return None
        _set_ending(job, ending)
    return job


def close_issue_job(job_id: str, *, code: str, message: str) -> None:
    """Durably end an open issue job after repeated workflow failures.

    Safe if the job was already ended, launched an epoch, or deleted.
    """
    try:
        stopped = _end(job_id, IssueJobEnding(code=code, message=message))
    except AgentFixIssueJob.DoesNotExist:
        return
    if stopped is not None and stopped.baseline_run is not None:
        _cancel_run(stopped.baseline_run)


def _cancel_run(run: HostedHarnessJob) -> None:
    """Cancel the baseline. Nothing but its workflow reads the cancel request, so when
    the workflow cannot be told, the gateway cancels the run itself."""
    request_cancellation(run, "user_canceled")
    try:
        cancel_hosted_harness_gateway_workflow(str(run.id))
    except Exception:
        logger.exception("agent_fix_issue_baseline_cancel_failed", run=str(run.id))
        try:
            HostedHarnessGateway().cancel(run, reason="user_canceled")
        except Exception:
            # Stop, and a launch whose workflow would not start, still answer: a
            # later Stop of the ended job cancels the baseline it left running.
            logger.exception(
                "agent_fix_issue_baseline_gateway_cancel_failed", run=str(run.id)
            )


def stop_issue_job(job: AgentFixIssueJob) -> AgentFixIssueJob:
    """Stop a job before its epoch starts. Its baseline is canceled; before Run
    Epoch, its builder is retired and its import discarded as the job ends. Sandbox
    cleanup can retry independently. The scenarios Run Epoch added stay in the
    suite. A launched job's epoch stops on its own page."""
    promotion_reads = (
        read_promotion_candidates(job.evidence_import)
        if issue_job_phase(job)
        not in (IssueJobPhase.LAUNCHED, IssueJobPhase.ENDED, IssueJobPhase.MEASURING)
        else RepeatReads()
    )
    with transaction.atomic():
        locked = (
            AgentFixIssueJob.no_workspace_objects.select_for_update(of=("self",))
            .select_related("evidence_import", "baseline_run")
            .get(id=job.id)
        )
        phase = issue_job_phase(locked)
        if phase == IssueJobPhase.LAUNCHED:
            raise _refused(
                "issue_epoch_launched",
                "This epoch has started. Stop it on its own page.",
                fix_run_id=str(locked.fix_run_id),
            )
        if phase == IssueJobPhase.ENDED:
            # Asked again after a cancel failed: a baseline the ended job left
            # running is canceled again.
            stray = (
                locked.baseline_run
                if locked.fix_run_id is None
                and locked.baseline_run is not None
                and locked.baseline_run.state not in FINISHED_RUN_STATES
                else None
            )
        else:
            if phase != IssueJobPhase.MEASURING:
                discard_evidence_import(
                    locked.evidence_import,
                    stop_builder=True,
                    promotion_reads=promotion_reads,
                )
            # Ended first, under the job's lock, so the epoch cannot launch from it.
            _set_ending(locked, STOPPED)
            stray = locked.baseline_run if phase == IssueJobPhase.MEASURING else None
    if stray is not None:
        _cancel_run(stray)
    return locked
