"""Reads for Run Epoch from an Error Feed issue: the issue's sample, a job's phase and
epoch, and the links between an issue, its imports and its epochs."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any, cast
from uuid import UUID

import structlog
from django.conf import settings
from django.db.models import (
    Case,
    Count,
    Exists,
    F,
    OuterRef,
    Prefetch,
    Q,
    QuerySet,
    Subquery,
    UUIDField,
    Value,
    When,
)
from django.db.models.functions import Coalesce

from simulate.models import (
    AgentDefinition,
    AgentFixCandidate,
    AgentFixIssueJob,
    AgentFixRun,
    EvidenceImport,
    EvidenceImportCase,
    HarnessAgentVersionRuntime,
    HarnessSuiteMember,
    HostedHarnessJob,
)
from simulate.pydantic_schemas.agent_fix import (
    BUDGET_CREDITS_MAX,
    MAX_MINUTES_MAX,
    FixStep,
)
from simulate.pydantic_schemas.agent_fix_issue import (
    SAMPLE_ALTERNATES,
    SAMPLE_PICKS,
    SAMPLE_POOL,
    IssueJobPhase,
    IssueSample,
    PickReason,
    SamplePick,
    SampleUnit,
)
from simulate.selectors.agent_environments import owned_by_any
from simulate.selectors.agent_epoch_constraints import (
    agent_for_environment,
    read_epoch_constraints,
)
from simulate.selectors.agent_fix import (
    agent_blocker,
    environment_state_blocker,
    fix_lineages,
    fix_winner,
    fresh_draft_pieces,
    is_continuable,
    is_retryable,
    launch_surfaces,
    limited_validation,
    retries_taking_the_retry,
    unsaved_changes,
)
from simulate.selectors.environment_documents import version_contract
from simulate.selectors.evidence_import import SessionTraces, import_bundle
from simulate.services.agent_fix_agents import (
    VersionedSourceAgent,
    agent_kind,
    pickable_environments,
)
from simulate.services.harness_environment import agent_type, environment_name
from simulate.services.harness_versioning import drafts
from simulate.services.hosted_harness import HostedHarnessError
from simulate.utils.recording_visibility import EVERY_URL_KEYS, without_recordings
from tracer.models.project import Project
from tracer.models.trace_error_analysis import TraceErrorGroup
from tracer.models.trace_grouping import TraceGroupingIssueState
from tracer.queries.feed import _current_memberships, is_voice_project
from tracer.queries.grouping_redirect import (
    MAX_ISSUE_REDIRECT_EDGES,
    resolve_issue_redirect,
    resolve_issue_row,
)

logger = structlog.get_logger(__name__)

# Explicit tool-call syntax (`foo_bar(`) referenced in diagnosis text.
_TOOL_NAME_RE = re.compile(r"\b([a-z][a-z0-9]*_[a-z0-9_]+)\s*\(")

# Rows of the issue's newest members read to fill the pool: one trace can hold several.
_RECENT_ROWS = SAMPLE_POOL * 5
# The Observe kinds a sample imports as.
_OBSERVE_KINDS = (
    EvidenceImport.SourceKind.SESSION,
    EvidenceImport.SourceKind.CALL,
    EvidenceImport.SourceKind.TRACE,
)
# A case that can join the suite at Run Epoch: drafted, or a repeat of a scenario the
# environment's suite already holds from an earlier import.
RUNNABLE_CASES = Q(status=EvidenceImportCase.Status.DRAFTED) | Q(
    status=EvidenceImportCase.Status.DUPLICATE,
    duplicate_of__status=EvidenceImportCase.Status.ADDED,
)


def requested_issue(cluster_id: str, project: Project) -> TraceErrorGroup | None:
    """The live issue ``cluster_id`` names in ``project``: the issue itself, or the one
    its merges redirect to."""
    found = resolve_issue_redirect(cluster_id, [str(project.id)])
    if found is None:
        return None
    return TraceErrorGroup.objects.filter(
        cluster_id=found["resolved_cluster_id"],
        project=project,
        target_type="error_feed",
    ).first()


def live_issue(issue: TraceErrorGroup | None) -> TraceErrorGroup | None:
    """The issue as the feed shows it now: itself, or the live issue its merges redirect
    to; None once no live issue is left."""
    if issue is None or not issue.deleted:
        return issue
    return resolve_issue_row(issue)


def environment_blocker(environment: HostedHarnessJob) -> HostedHarnessError | None:
    """Why an epoch cannot be run from an issue on the environment now; None when it
    can. In launch_blocker's order: an agent Epoch can change, on a deployment that can
    change it, then the environment built and idle, and no unsaved changes for the
    builder to draft over."""
    if blocked := agent_blocker(environment) or environment_state_blocker(environment):
        return blocked
    if not drafts.drafts_apply(environment):
        return HostedHarnessError(
            "drafts_unavailable",
            "This environment keeps no unsaved changes, so scenarios cannot be"
            " drafted in it.",
            status_code=409,
        )
    if unsaved := unsaved_changes(fresh_draft_pieces(environment)):
        return HostedHarnessError(
            "fix_draft_open",
            f"This environment has unsaved {unsaved} changes. Save or discard them,"
            " then Run Epoch.",
            status_code=409,
        )
    return None


def unpicked_blocker(environments: QuerySet[HostedHarnessJob]) -> HostedHarnessError:
    """Why a plan names no environment: none of ``environments`` (the caller's) can run
    an epoch, or one can and none is picked for the issue's project yet."""
    if pickable_environments(environments.filter(deleted=False)).exists():
        return HostedHarnessError(
            "environment_not_picked",
            "Pick the environment that tests this issue's agent. This project's next"
            " epochs use it too.",
            status_code=409,
        )
    return HostedHarnessError(
        "environment_none",
        "No environment can run an epoch yet. An epoch runs on an uploaded or GitHub"
        " agent: build an environment for this issue's agent, then come back.",
        status_code=409,
    )


def _groups_sessions(issue: TraceErrorGroup) -> bool:
    """Whether the issue's members are sessions (a session-eval issue), not traces."""
    return issue.eval_target_type == "session"


def _uuids(values: Iterable[Any]) -> list[str]:
    found = []
    for value in values:
        try:
            found.append(str(UUID(str(value))))
        except ValueError:
            continue
    return found


def _feed_picks(issue: TraceErrorGroup) -> tuple[list[str], list[str]]:
    """The traces the feed itself points at, still members: its examples of the issue
    (its prototypes' traces, in their order), and the traces its root-cause analysis
    cited. None for an issue of sessions."""
    if _groups_sessions(issue):
        return [], []
    members = _current_memberships().filter(cluster=issue)
    state = TraceGroupingIssueState.objects.filter(cluster=issue).first()
    prototypes = _uuids(state.prototype_occurrence_ids if state else [])
    traces = (
        {
            str(finding): str(trace)
            for finding, trace in members.filter(finding_id__in=prototypes).values_list(
                "finding_id", "trace_id"
            )
        }
        if prototypes
        else {}
    )
    examples = [traces[one] for one in prototypes if one in traces]
    cited = _uuids(issue.rca_evidence_trace_ids or [])[:SAMPLE_POOL]
    held = (
        {
            str(one)
            for one in members.filter(trace_id__in=cited).values_list(
                "trace_id", flat=True
            )
        }
        if cited
        else set()
    )
    return examples, [one for one in cited if one in held]


def pick_reasons(
    issue: TraceErrorGroup, member_ids: list[str]
) -> dict[str, PickReason]:
    """Why each member is in a sample: one of the feed's examples, a trace its
    root-cause analysis cited, or else a member picked from the rest."""
    examples, cited = (set(found) for found in _feed_picks(issue))
    return {
        member: "example"
        if member in examples
        else "cited"
        if member in cited
        else "recent"
        for member in member_ids
    }


def _pool(issue: TraceErrorGroup) -> list[tuple[str, PickReason]]:
    """The members to pick from, each once, in the order they are offered: the feed's
    own examples, the traces its root-cause analysis cited, then the newest members.
    At most SAMPLE_POOL members, read from at most _RECENT_ROWS rows."""
    pool: dict[str, PickReason] = {}

    def offer(ids: Iterable[Any], reason: PickReason) -> None:
        for one in ids:
            if one is not None and len(pool) < SAMPLE_POOL:
                pool.setdefault(str(one), reason)

    examples, cited = _feed_picks(issue)
    offer(examples, "example")
    offer(cited, "cited")
    column = "trace_session_id" if _groups_sessions(issue) else "trace_id"
    members = _current_memberships().filter(cluster=issue)
    offer(
        members.filter(**{f"{column}__isnull": False})
        .order_by("-created_at", "-id")
        .values_list(column, flat=True)[:_RECENT_ROWS],
        "recent",
    )
    return list(pool.items())


def _clickhouse_read_errors() -> tuple[type[Exception], ...]:
    errors: list[type[Exception]] = [TimeoutError]
    from tracer.services.clickhouse.client import CLICKHOUSE_AVAILABLE, CHError

    if CLICKHOUSE_AVAILABLE:
        errors.append(CHError)
    try:
        from clickhouse_connect.driver.exceptions import ClickHouseError
    except ImportError:
        pass
    else:
        errors.append(ClickHouseError)
    return tuple(errors)


def member_units(
    issue: TraceErrorGroup, member_ids: list[str]
) -> dict[str, tuple[SampleUnit, str, str | None]]:
    """Each member's unit, the id its import reads, and when it started. A session
    member is a session. A trace is a call when its root is a conversation, else it is
    read through its session when it has one, else alone; so a trace's unit is the
    same in every sample. One bounded read of the traces' roots; a trace with no root
    left is left out."""
    if _groups_sessions(issue):
        return {member: ("session", member, None) for member in member_ids}
    from tracer.services.clickhouse.v2 import get_reader

    try:
        with get_reader() as reader:
            roots = reader.trace_units(member_ids, project_id=str(issue.project_id))
    except _clickhouse_read_errors() as exc:
        logger.warning(
            "agent_fix_issue_member_units_read_failed",
            issue=str(issue.id),
            project_id=str(issue.project_id),
            exc_info=True,
        )
        raise HostedHarnessError(
            "fix_traces_unreadable",
            "Could not read this issue's traces; try again.",
            status_code=503,
            retryable=True,
        ) from exc
    units: dict[str, tuple[SampleUnit, str, str | None]] = {}
    for trace_id, root in roots.items():
        unit: SampleUnit
        if root.observation_type == "conversation":
            unit, source = "call", trace_id
        elif root.session_id:
            unit, source = "session", root.session_id
        else:
            unit, source = "trace", trace_id
        units[trace_id] = (unit, source, root.start_time.isoformat())
    return units


def sources_in_review(
    environment: HostedHarnessJob,
    *,
    candidates: Iterable[tuple[str, str]] | None = None,
) -> set[tuple[str, str]]:
    """The Observe sources the environment's other imports still draft or review: a new
    import of one becomes their repeat, which cannot join the suite until they do.
    When ``candidates`` is given, only those ``(source_kind, source_id)`` pairs are
    checked."""
    qs = EvidenceImportCase.no_workspace_objects.filter(
        evidence_import__environment=environment,
        evidence_import__deleted=False,
        evidence_import__source_kind__in=_OBSERVE_KINDS,
        status__in=(
            EvidenceImportCase.Status.PENDING,
            EvidenceImportCase.Status.DRAFTED,
        ),
        duplicate_of__isnull=True,
    )
    if candidates is not None:
        by_kind: dict[str, set[str]] = {}
        for kind, source_id in candidates:
            if kind in _OBSERVE_KINDS:
                by_kind.setdefault(kind, set()).add(source_id)
        if not by_kind:
            return set()
        candidate_q = Q()
        for kind, source_ids in by_kind.items():
            candidate_q |= Q(
                evidence_import__source_kind=kind,
                source_id__in=source_ids,
            )
        qs = qs.filter(candidate_q)
    return set(qs.values_list("evidence_import__source_kind", "source_id"))


def issue_sample(
    issue: TraceErrorGroup,
    environment: HostedHarnessJob | None,
    *,
    picks: int = SAMPLE_PICKS,
    alternates: int = SAMPLE_ALTERNATES,
) -> IssueSample:
    """A small, varied sample of the issue's members, the same for the same issue
    state. The unit is the first member's; members of another unit, a second member of
    one session, and sources another import of ``environment`` reviews now are left
    out. The rest beyond ``picks`` are the alternates offered to swap one for."""
    pool = _pool(issue)
    units = member_units(issue, [member for member, _ in pool])
    candidates = {(kind, source) for kind, source, _ in units.values()}
    busy = (
        sources_in_review(environment, candidates=candidates)
        if environment is not None
        else set()
    )
    chosen: list[SamplePick] = []
    unit: SampleUnit | None = None
    seen: set[str] = set()
    for member, reason in pool:
        found = units.get(member)
        if found is None:
            continue
        kind, source, started = found
        unit = unit or kind
        if kind != unit or source in seen or (kind, source) in busy:
            continue
        seen.add(source)
        chosen.append(
            SamplePick(
                member_id=member,
                unit=kind,
                source_id=source,
                reason=reason,
                started_at=started,
            )
        )
        if len(chosen) == picks + alternates:
            break
    return IssueSample(unit=unit, picks=chosen[:picks], alternates=chosen[picks:])


def members_of(issue: TraceErrorGroup, member_ids: list[str]) -> set[str]:
    """Which of ``member_ids`` are live members of the issue: one indexed read."""
    column = "trace_session_id" if _groups_sessions(issue) else "trace_id"
    ids = _uuids(member_ids)
    if not ids:
        return set()
    return {
        str(one)
        for one in _current_memberships()
        .filter(cluster=issue, **{f"{column}__in": ids})
        .values_list(column, flat=True)
    }


def runnable_cases(evidence_import: EvidenceImport) -> QuerySet[EvidenceImportCase]:
    return EvidenceImportCase.no_workspace_objects.filter(
        RUNNABLE_CASES, evidence_import=evidence_import
    )


def issue_job_phase(job: AgentFixIssueJob) -> IssueJobPhase:
    """Where the job is, from what it holds. Before Run Epoch the import says: the
    builder drafts while it has a drafting job, and with none left the job waits for
    review when a case can run, and is blocked when none can."""
    if job.ending:
        return IssueJobPhase.ENDED
    if job.fix_run_id is not None:
        return IssueJobPhase.LAUNCHED
    if job.baseline_run_id is not None:
        return IssueJobPhase.MEASURING
    if job.evidence_import.drafting_job_id is not None:
        return IssueJobPhase.DRAFTING
    runnable = getattr(job, "has_runnable_case", None)
    if runnable is None:
        runnable = runnable_cases(job.evidence_import).exists()
    if runnable:
        return IssueJobPhase.REVIEW
    return IssueJobPhase.BLOCKED


def job_epoch(job: AgentFixIssueJob) -> AgentFixRun | None:
    """The job's newest epoch: the one it launched, or the retry that started it again."""
    if job.fix_run_id is None:
        return None
    current = job.fix_run
    while (
        retry := AgentFixRun.no_workspace_objects.filter(retried_from=current)
        .order_by("-created_at")
        .first()
    ) is not None:
        current = retry
    return current


def is_open(job: AgentFixIssueJob) -> bool:
    """Whether the job still holds its issue: it drafts, waits for review or measures, or
    its epoch is still active. A blocked or ended job does not."""
    phase = issue_job_phase(job)
    if phase == IssueJobPhase.LAUNCHED:
        epoch = job_epoch(job)
        return epoch is not None and epoch.state in AgentFixRun.ACTIVE_STATES
    return phase in (
        IssueJobPhase.DRAFTING,
        IssueJobPhase.REVIEW,
        IssueJobPhase.MEASURING,
    )


def _merged_into(projects: dict[UUID, UUID]) -> dict[UUID, UUID]:
    """Each issue whose merges redirect to one of the issues in ``projects`` (their
    project by id), with the first of them it reaches; each reaches itself. Read back
    as resolve_issue_redirect reads forward: through retired Error Feed issues of the
    same project, up to MAX_ISSUE_REDIRECT_EDGES merges (the issues themselves at 0,
    the farthest at MAX_ISSUE_REDIRECT_EDGES). One read per merge back, over the
    issues the previous read reached."""
    reaches = {one: one for one in projects}
    frontier = set(projects)
    for _ in range(MAX_ISSUE_REDIRECT_EDGES):
        if not frontier:
            break
        retired = list(
            TraceErrorGroup.all_objects.filter(
                redirect_to_id__in=frontier, deleted=True, target_type="error_feed"
            ).values_list("id", "redirect_to_id", "project_id")
        )
        frontier = set()
        for one, into, project_id in retired:
            if one in reaches or project_id != projects[reaches[into]]:
                continue
            reaches[one] = reaches[into]
            frontier.add(one)
    return reaches


def _issue_jobs(
    issues: Iterable[TraceErrorGroup], environments: QuerySet[HostedHarnessJob] | None
) -> QuerySet[AgentFixIssueJob]:
    """Jobs of ``issues`` and every retired issue merged into them, annotated with
    their live issue id (``live_id``)."""
    projects = {
        issue.id: issue.project_id for issue in issues if issue.project_id is not None
    }
    if not projects:
        return AgentFixIssueJob.no_workspace_objects.none()
    roots = _merged_into(projects)
    source = "evidence_import__source_issue_id"
    jobs = AgentFixIssueJob.no_workspace_objects.filter(
        environment__deleted=False, evidence_import__source_issue_id__in=list(roots)
    )
    if environments is not None:
        jobs = jobs.filter(environment__in=environments)
    merged: dict[UUID, list[UUID]] = {}
    for pk, root in roots.items():
        if pk != root:
            merged.setdefault(root, []).append(pk)
    branches = [
        When(
            evidence_import__source_issue_id__in=pks,
            then=Value(root, output_field=UUIDField()),
        )
        for root, pks in merged.items()
    ]
    return jobs.annotate(
        live_id=Case(*branches, default=F(source), output_field=UUIDField())
    ).select_related(
        "environment", "evidence_import__source_issue", "baseline_run", "fix_run"
    )


def jobs_of_issues(
    issues: Iterable[TraceErrorGroup],
    *,
    environments: QuerySet[HostedHarnessJob] | None = None,
) -> dict[UUID, list[AgentFixIssueJob]]:
    """Each issue's jobs, newest first, with the jobs of the issues merged into it, as
    many merges back as live_issue follows forward; only jobs on ``environments`` when
    given. A job on a deleted environment is gone with it: it holds its issue no
    more."""
    found: dict[UUID, list[AgentFixIssueJob]] = {}
    for job in _issue_jobs(issues, environments).order_by("-created_at", "-id"):
        live_id: UUID = cast(Any, job).live_id
        found.setdefault(live_id, []).append(job)
    return found


def issue_status_page(
    issues: list[TraceErrorGroup], environments: QuerySet[HostedHarnessJob]
) -> dict[UUID, dict[str, Any]]:
    """The newest visible job per live issue, with its newest retry."""
    if not issues:
        return {}
    by_id = {issue.pk: issue for issue in issues}
    jobs = list(
        _issue_jobs(issues, environments)
        .annotate(
            has_runnable_case=Exists(
                EvidenceImportCase.no_workspace_objects.filter(
                    RUNNABLE_CASES, evidence_import_id=OuterRef("evidence_import_id")
                )
            )
        )
        .order_by("live_id", "-created_at", "-id")
        .distinct("live_id")
    )
    epochs = _status_epochs(jobs)
    result: dict[UUID, dict[str, Any]] = {}
    for job in jobs:
        live_id: UUID = cast(Any, job).live_id
        epoch = epochs.get(job.fix_run_id) if job.fix_run_id is not None else None
        result[live_id] = _job_view(job, by_id[live_id], epoch)
    return result


def _status_epochs(jobs: Iterable[AgentFixIssueJob]) -> dict[UUID, AgentFixRun]:
    newest: dict[UUID, UUID] = {
        job.fix_run_id: job.fix_run_id for job in jobs if job.fix_run_id is not None
    }
    frontier = set(newest)
    seen = set(frontier)
    while frontier:
        children = dict(
            AgentFixRun.no_workspace_objects.filter(retried_from_id__in=frontier)
            .order_by("retried_from_id", "-created_at", "-pk")
            .distinct("retried_from_id")
            .values_list("retried_from_id", "pk")
        )
        newest = {root: children.get(pk, pk) for root, pk in newest.items()}
        frontier = set(children.values()) - seen
        seen.update(frontier)
    numbers = (
        AgentFixRun.no_workspace_objects.filter(
            environment_id=OuterRef("environment_id"),
            created_at__lte=OuterRef("created_at"),
        )
        .order_by()
        .values("environment_id")
        .annotate(total=Count("pk"))
        .values("total")
    )
    epochs = {
        run.pk: run
        for run in AgentFixRun.no_workspace_objects.filter(pk__in=newest.values())
        .annotate(
            number=Subquery(numbers),
            retry_taken=Exists(
                retries_taking_the_retry(
                    Coalesce(
                        OuterRef("retried_from_id"),
                        OuterRef("pk"),
                        output_field=UUIDField(),
                    )
                )
            ),
        )
        .prefetch_related(
            Prefetch(
                "candidates",
                queryset=AgentFixCandidate.objects.filter(
                    outcome=AgentFixCandidate.Outcome.WINNER
                ).only("fix_run_id", "outcome", "pull_request_url"),
            )
        )
    }
    return {root: epochs[pk] for root, pk in newest.items() if pk in epochs}


# An issue has one open job, whichever environment it runs in. A caller who cannot
# open that job is told only that it exists.
OPEN_ELSEWHERE = (
    "An epoch from this issue is already in progress in another environment."
)


def open_job(issue: TraceErrorGroup) -> AgentFixIssueJob | None:
    """The issue's open job, in whichever environment it runs."""
    return next(
        (job for job in jobs_of_issues([issue]).get(issue.id, []) if is_open(job)),
        None,
    )


def import_open_job(evidence_import: EvidenceImport) -> AgentFixIssueJob | None:
    """The import's open job, if it has one: an ended job leaves the import free to
    run Epoch again."""
    return next(
        (
            job
            for job in AgentFixIssueJob.no_workspace_objects.filter(
                evidence_import=evidence_import
            ).select_related("evidence_import", "fix_run")
            if is_open(job)
        ),
        None,
    )


def can_open(job: AgentFixIssueJob, environments: QuerySet[HostedHarnessJob]) -> bool:
    """Whether ``job`` runs in one of the caller's ``environments``: only then is its id
    named to the caller."""
    return environments.filter(id=job.environment_id).exists()


def jobs_of_epochs(
    fix_runs: Iterable[AgentFixRun],
) -> dict[UUID, AgentFixIssueJob]:
    """The job each epoch came from: the job that launched it, or the job of the epoch
    it retries."""
    roots = {run_id: lineage[-1] for run_id, lineage in fix_lineages(fix_runs).items()}
    if not roots:
        return {}
    jobs = {
        job.fix_run_id: job
        for job in AgentFixIssueJob.no_workspace_objects.filter(
            fix_run_id__in=set(roots.values())
        ).select_related("evidence_import__source_issue__project")
    }
    return {run_id: jobs[root] for run_id, root in roots.items() if root in jobs}


def measuring_job(environment: HostedHarnessJob) -> AgentFixIssueJob | None:
    """The job whose baseline runs on the environment now: it holds the environment
    until its epoch starts (launch_blocker reads the same rule)."""
    return (
        AgentFixIssueJob.no_workspace_objects.filter(
            environment=environment,
            baseline_run__isnull=False,
            fix_run__isnull=True,
            ending__isnull=True,
        )
        .select_related("evidence_import__source_issue")
        .first()
    )


def issue_scenarios(
    environment: HostedHarnessJob, scenario_keys: Iterable[str] | None = None
) -> dict[str, TraceErrorGroup | None]:
    """The issue each of the environment's issue scenarios came from, by key: added to
    its suite by an issue's import, named as the feed shows it now. Without
    ``scenario_keys``, the scenarios its default suite holds now, which the limit
    counts (issue_scenarios_max). An issue no longer live leaves its scenarios out of
    the names, not out of the count."""
    keys = list(
        scenario_keys
        if scenario_keys is not None
        else HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=environment.suite_version_id
        ).values_list("scenario_key", flat=True)
    )
    if not keys:
        return {}
    cases = (
        EvidenceImportCase.no_workspace_objects.filter(
            evidence_import__environment=environment,
            evidence_import__deleted=False,
            evidence_import__source_issue__isnull=False,
            status=EvidenceImportCase.Status.ADDED,
            scenario_key__in=keys,
        )
        .select_related("evidence_import__source_issue")
        .order_by("evidence_import__created_at", "position")
    )
    live: dict[UUID, TraceErrorGroup | None] = {}
    found: dict[str, TraceErrorGroup | None] = {}
    for case in cases:
        issue = case.evidence_import.source_issue
        if issue is None:  # the filter reads only imports of an issue
            continue
        if issue.id not in live:
            live[issue.id] = live_issue(issue)
        found.setdefault(case.scenario_key, live[issue.id])
    return found


def issue_scenarios_max() -> int:
    return settings.AGENT_FIX_ISSUE_SCENARIOS_MAX


def _epoch_view(epoch: AgentFixRun) -> dict[str, Any]:
    winner = fix_winner(epoch)
    return {
        "id": epoch.id,
        # Its place among the environment's epochs: "Epoch 6".
        "number": epoch.number
        if hasattr(epoch, "number")
        else AgentFixRun.no_workspace_objects.filter(
            environment_id=epoch.environment_id, created_at__lte=epoch.created_at
        ).count(),
        "environment_id": epoch.environment_id,
        "state": epoch.state,
        "step": FixStep.DONE.value
        if epoch.state not in AgentFixRun.ACTIVE_STATES
        else epoch.step or None,
        "failure_code": (epoch.failure or {}).get("code"),
        "retryable": is_retryable(epoch),
        "continuable": is_continuable(epoch),
        "limited_validation": limited_validation(epoch),
        "pull_request_url": (winner.pull_request_url or None) if winner else None,
    }


def issue_view(issue: TraceErrorGroup | None) -> dict[str, Any] | None:
    if issue is None:
        return None
    return {
        "cluster_id": issue.cluster_id,
        "project_id": issue.project_id,
        "title": issue.title or None,
    }


def launch_defaults(environment: HostedHarnessJob | None) -> dict[str, Any]:
    """What Run Epoch's form starts from on the environment: the parts of the agent an
    epoch may change, and the budget and margins, within their limits. The rest comes
    from the baseline at launch."""
    try:
        offered = agent_kind(environment).surfaces if environment else frozenset()
    except HostedHarnessError:
        offered = frozenset()
    agent = agent_for_environment(environment)
    constraints = read_epoch_constraints(agent)
    return {
        "surfaces": [
            one.model_dump(mode="json")
            for one in launch_surfaces(
                offered, agent_surfaces=set(constraints.surfaces)
            )
        ],
        "locked_paths": list(constraints.locked_paths),
        "budget_credits": constraints.budget_credits,
        "budget_credits_max": BUDGET_CREDITS_MAX,
        "max_minutes_max": MAX_MINUTES_MAX,
        "reply_latency_margin_pct": constraints.reply_latency_margin_pct,
        "cost_margin_pct": constraints.cost_margin_pct,
        "agent_constraints": constraints.model_dump(mode="json")
        if agent is not None
        else None,
    }


def issue_job_view(
    job: AgentFixIssueJob,
    *,
    detail: bool = False,
    readable: frozenset[str] | None = None,
    traces: SessionTraces | None = None,
    redacted: bool = False,
) -> dict[str, Any]:
    """The job as the issue page and the CLI read it: its phase, its issue as the feed
    shows it now, its sample, and its baseline and newest epoch once it has them.
    ``readable``: for a coding agent, the environment's cases it may read; its import
    leaves out the others (import_bundle, with what Observe said this request,
    ``traces``). ``redacted``: its import's texts redacted, as import_bundle."""
    return _job_view(
        job,
        live_issue(job.evidence_import.source_issue),
        job_epoch(job),
        detail=detail,
        readable=readable,
        traces=traces,
        redacted=redacted,
    )


def _job_view(
    job: AgentFixIssueJob,
    issue: TraceErrorGroup | None,
    epoch: AgentFixRun | None,
    *,
    detail: bool = False,
    readable: frozenset[str] | None = None,
    traces: SessionTraces | None = None,
    redacted: bool = False,
) -> dict[str, Any]:
    baseline = job.baseline_run
    view: dict[str, Any] = {
        "id": job.id,
        "phase": issue_job_phase(job).value,
        "issue": issue_view(issue),
        "environment": {
            "id": job.environment_id,
            "name": environment_name(job.environment),
        },
        "sample": job.sample,
        "ending": job.ending,
        "baseline": {
            "test_execution_id": baseline.test_execution_id,
            "state": baseline.state,
            "scenarios": baseline.scenario_count,
            "completed_count": baseline.completed_count,
            "failed_count": baseline.failed_count,
        }
        if baseline is not None
        else None,
        "epoch": _epoch_view(epoch) if epoch is not None else None,
        "created_at": job.created_at,
    }
    if detail:
        view["evidence_import"] = import_bundle(
            job.evidence_import, readable=readable, traces=traces, redacted=redacted
        )
        view["defaults"] = launch_defaults(job.environment)
        raw_override = (
            job.launch.get("diagnosis_override")
            if isinstance(job.launch, Mapping)
            else None
        )
        view["diagnosis_override"] = (
            str(raw_override).strip() or None if raw_override is not None else None
        )
    return view


def _project_agent_filter(project: Project) -> Q:
    return Q(production_project_id=project.id) | Q(
        observability_provider__project_id=project.id,
        observability_provider__enabled=True,
        observability_provider__deleted=False,
    )


def linked_agent_for_project(project: Project) -> dict[str, Any] | None:
    """The AgentDefinition linked to ``project`` (via production_project or active
    observability_provider), with its source_kind and whether Epoch can edit it."""
    agent = (
        AgentDefinition.no_workspace_objects.filter(
            _project_agent_filter(project), deleted=False
        )
        .order_by("-created_at")
        .first()
    )
    if agent is None:
        return None
    runtime = (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_definition_id=agent.id, deleted=False
        )
        .exclude(preflight_status=HarnessAgentVersionRuntime.PreflightStatus.DISCARDED)
        .order_by("-created_at")
        .only("source_kind")
        .first()
    )
    if runtime is not None:
        source_kind = str(runtime.source_kind)
        editable = runtime.source_kind in VersionedSourceAgent.EDITABLE
    else:
        source_kind = str(agent.provider or "")
        editable = False
    return {
        "id": agent.id,
        "name": agent.agent_name,
        "source_kind": source_kind,
        "editable": editable,
    }


def issue_mechanism(issue: TraceErrorGroup) -> Mapping[str, Any]:
    """The Omega grouping mechanism dict for ``issue``, or empty dict if absent."""
    state = (
        TraceGroupingIssueState.objects.filter(cluster=issue).only("mechanism").first()
    )
    return state.mechanism if state and isinstance(state.mechanism, Mapping) else {}


def issue_diagnosis(
    issue: TraceErrorGroup,
    *,
    mechanism: Mapping[str, Any] | None = None,
) -> dict[str, str | None] | None:
    """Diagnosis summary for an Error Feed issue from its description and Omega grouping
    mechanism; ``None`` when all fields are empty."""
    mech = issue_mechanism(issue) if mechanism is None else mechanism
    description = (
        (issue.combined_description or "").strip()
        or str(mech.get("mechanism") or "").strip()
        or None
    )
    fix_hypothesis = str(mech.get("fix_hypothesis") or "").strip() or None
    falsifier = str(mech.get("falsifier") or "").strip() or None
    if description is None and fix_hypothesis is None and falsifier is None:
        return None
    return {
        "description": description,
        "fix_hypothesis": fix_hypothesis,
        "falsifier": falsifier,
    }


# The longest diagnosis override a launch takes (IssueLaunch.diagnosis_override).
_OVERRIDE_MAX = 4000


def issue_rca(issue: TraceErrorGroup | None) -> dict[str, str | None]:
    """The issue's last root-cause analysis: its synthesis, which the epoch's request
    carries, and its proposed fix, which starts Run Epoch's suggested change (cut to
    what an override takes). Both follow the Error Feed RCA rule (always served
    without URLs). Each None when blank; both None for an issue of sessions."""
    if issue is None or _groups_sessions(issue):
        return {"synthesis": None, "fix": None}
    synthesis_raw = (issue.rca_synthesis or "").strip()
    fix_raw = (issue.rca_fix or "").strip()
    synthesis = (
        str(without_recordings(synthesis_raw, EVERY_URL_KEYS)).strip()
        if synthesis_raw
        else ""
    )
    fix_clean = (
        str(without_recordings(fix_raw, EVERY_URL_KEYS)).strip() if fix_raw else ""
    )
    return {
        "synthesis": synthesis or None,
        "fix": fix_clean[:_OVERRIDE_MAX].strip() or None,
    }


def issue_fit_warnings(
    issue: TraceErrorGroup,
    environment: HostedHarnessJob | None,
    sample: IssueSample,
    *,
    mechanism: Mapping[str, Any] | None = None,
) -> list[dict[str, str]]:
    """Non-blocking fit warnings comparing ``issue``/``sample`` against ``environment``.
    Always fails open so plan generation never breaks on incomplete metadata."""
    if environment is None:
        return []
    warnings: list[dict[str, str]] = []
    try:
        env_modality = agent_type(environment)
        voice_issue = sample.unit == "call" or is_voice_project(issue.project_id)
        if voice_issue and env_modality != "voice":
            warnings.append(
                {
                    "code": "modality_mismatch",
                    "message": (
                        "This issue comes from voice calls, but the selected"
                        " environment tests a chat agent."
                    ),
                }
            )
        elif (
            sample.unit in ("session", "trace")
            and not voice_issue
            and env_modality == "voice"
        ):
            warnings.append(
                {
                    "code": "modality_mismatch",
                    "message": (
                        "This issue comes from text traces, but the selected"
                        " environment tests a voice agent."
                    ),
                }
            )
    except Exception:
        logger.warning("issue_fit_modality_check_failed", exc_info=True)

    try:
        contract = version_contract(environment)
        raw_tools = contract.get("tools") if isinstance(contract, Mapping) else None
        env_tools: set[str] = set()
        if isinstance(raw_tools, list):
            for entry in raw_tools:
                if isinstance(entry, Mapping) and entry.get("name"):
                    env_tools.add(str(entry["name"]).strip().lower())
                elif isinstance(entry, str) and entry.strip():
                    env_tools.add(entry.strip().lower())
        if env_tools:
            mech = issue_mechanism(issue) if mechanism is None else mechanism
            mentioned: list[str] = []
            for key in ("tools", "tool_names"):
                raw = mech.get(key)
                if isinstance(raw, list):
                    for item in raw:
                        if isinstance(item, str) and item.strip():
                            mentioned.append(item.strip())
            texts = [
                str(mech.get("mechanism") or ""),
                str(mech.get("fix_hypothesis") or ""),
                str(mech.get("falsifier") or ""),
                str(issue.combined_description or ""),
            ]
            for text in texts:
                for name in _TOOL_NAME_RE.findall(text):
                    if name:
                        mentioned.append(name)
            missing = list(
                dict.fromkeys(
                    name for name in mentioned if name.lower() not in env_tools
                )
            )
            if missing:
                warnings.append(
                    {
                        "code": "missing_tools",
                        "message": (
                            "This issue references tool(s) not declared in this"
                            f" environment: {', '.join(missing[:5])}."
                        ),
                    }
                )
    except Exception:
        logger.warning("issue_fit_tools_check_failed", exc_info=True)

    return warnings


def default_environment(
    project: Project, environments: QuerySet[HostedHarnessJob]
) -> HostedHarnessJob | None:
    """Resolve the default environment for ``project`` among ``environments``:
    first an environment owned by an AgentDefinition linked to the project (preferring
    newest ready pickable, then newest ready), falling back to the project's last
    Run Epoch from an issue."""
    agent_ids = list(
        AgentDefinition.no_workspace_objects.filter(
            _project_agent_filter(project), deleted=False
        ).values_list("id", flat=True)
    )
    if agent_ids:
        ready = environments.filter(
            deleted=False,
            environment__isnull=True,
            state=HostedHarnessJob.State.COMPLETED,
        ).filter(owned_by_any(agent_ids))
        picked = pickable_environments(ready).order_by("-created_at", "-id").first()
        if picked is not None:
            return picked
        fallback_ready = ready.order_by("-created_at", "-id").first()
        if fallback_ready is not None:
            return fallback_ready

    last = (
        EvidenceImport.no_workspace_objects.filter(
            project=project,
            source_issue__isnull=False,
            environment__in=environments.filter(
                deleted=False, environment__isnull=True
            ),
        )
        .order_by("-created_at")
        .values_list("environment_id", flat=True)
        .first()
    )
    return environments.filter(id=last).first() if last else None
