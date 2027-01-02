"""Reads for an outside attempt: a fix a person's own coding agent submits, which an Epoch
verifies. The brief the coding agent fixes from, the request an attempt runs on, the
attempt's verdict, and an Epoch read with no held-back case named in it.

An attempt holds back only the cases its caller cannot read (readable_cases): for a coding
agent, its key or an MCP sign-in granted only its tools, every case its environment holds
back from it; with any other credential, none, and the brief and the verdict say so. Nothing
these reads give a coding agent names a held-back case, and Future AGI runs every candidate
and computes its verdict."""

import io
import math
import tarfile
import zlib
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from decimal import ROUND_CEILING, Decimal
from hashlib import sha256
from typing import Any, TypeVar
from uuid import UUID

import structlog
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import (
    Case,
    Count,
    DecimalField,
    Exists,
    F,
    OuterRef,
    Q,
    QuerySet,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Coalesce
from django.utils import timezone
from pydantic import ValidationError

from integrations.services.github_app import installation_connected
from simulate.models import (
    AgentFixCandidate,
    AgentFixRun,
    AgentVersion,
    CallExecution,
    EvidenceImport,
    EvidenceImportCase,
    HostedHarnessExecution,
    HostedHarnessJob,
    TestExecution,
)
from simulate.pydantic_schemas.agent_fix import (
    BUDGET_CREDITS_MAX,
    OUTSIDE_ATTEMPTS_MAX,
    SCENARIOS_MAX,
    AttemptTier,
    AttemptVerdict,
    CheckRecord,
    CodingAgentBrief,
    CodingAgentReader,
    CodingAgentTarget,
    Ending,
    FixRequest,
    FixStep,
    LaunchBlocked,
    LaunchEnvironment,
    LaunchOptions,
    LaunchScenario,
    LaunchSourceRun,
    OutsideAttempts,
    OutsideCandidate,
)
from simulate.selectors.agent_epoch_constraints import (
    agent_for_environment,
    agent_for_version,
    merge_locked_paths,
    read_epoch_constraints,
)
from simulate.selectors.agent_fix import (
    ENGINE_SLOT_Q,
    FINISHED_RUN_STATES,
    PLATFORM_FAILURE_CODES,
    TRANSCRIPT_CHARS,
    OrgEpochQuotaUsage,
    _source_run_result_blocker,
    agent_identity,
    base_commit,
    default_max_minutes,
    environment_split_history,
    fix_step,
    held_back_keys,
    launch_blocker,
    measured_automatically,
    models_called,
    org_epoch_admission_blocker,
    outside_attempt_hold_usd,
    run_number,
    scenario_results,
    source_failures,
    source_run_usage,
    split_held_back,
    split_seed,
    usage_blocker,
    verdict_tiers,
    with_spend,
)
from simulate.selectors.evidence_import import (
    SessionTraces,
    evidence_origins,
    tied_case_ids,
    unreadable_case_ids,
)
from simulate.selectors.held_back import coding_agent_reader
from simulate.services.agent_fix_agents import (
    AgentKind,
    VersionedSourceAgent,
    agent_kind,
)
from simulate.services.agent_fix_engine import (
    MAX_PATCH_BYTES,
    run_source_archive,
)
from simulate.services.agent_fix_tree import tree_blocker
from simulate.services.agent_fix_tree_counts import CACHE_ERRORS, over_tree_limits
from simulate.services.code_archives import commit_archive_record
from simulate.services.evidence_drafts import scenario_key_for
from simulate.services.harness_environment import (
    AGENT_TYPE_VOICE,
    _with_agent_type,
    environment_name,
)
from simulate.services.harness_usage import epoch_org_limits
from simulate.services.harness_verify import (
    preview_held_back,
    preview_required_held_back,
    read_held_back,
    require_held_back,
    retry_on_deadlock,
)
from simulate.services.harness_versioning.locked_versions import run_locked_version
from simulate.services.hosted_harness import HostedHarnessError

logger = structlog.get_logger(__name__)
_ARCHIVE_FILES_CACHE_TTL = 24 * 3600
_MONEY_STEP = Decimal("0.0001")

# What a read served by read_then_mark returns.
_Served = TypeVar("_Served")

HELD_BACK_RULE = (
    "Do not read held-back cases or any held-back field of an Epoch. Future AGI checks"
    " your fix on cases you were not given."
)
# An attempt holds none back for a caller that can read every case, and when no failing
# case is one its coding agent's key cannot read.
NONE_HELD_BACK = (
    "This run holds no case back. Future AGI checks your fix on the failing cases above"
    " and on the cases that pass today."
)
# The tiers whose detail a coding agent may read, as the engine tells its own proposer
# (verdict-service.mjs feedbackFor): the others are named, never shown, because the
# held-back, must-pass and repeats checks run on cases it was not given.
FEEDBACK_TIERS = frozenset({"static", "target"})
REASON_CHARS = 300
# The default budget's room over the worst-case hold: a check run holds its actual cost
# once that is more than the estimate.
BUDGET_HEADROOM = Decimal("1.25")
# What a coding agent is told to do once a run has nothing left for it to fix. Its key
# may start a run, but none of the routes it fixes with read a run a key started.
PERSON_RUNS_AGAIN = (
    "Ask a person to run the environment again, in the Future AGI app or with their"
    " own key, then fix the new run."
)


def outside_attempts(source_run: HostedHarnessJob) -> QuerySet[AgentFixRun]:
    """The outside attempts on a run, oldest first. An engine's own fix has no number."""
    return AgentFixRun.no_workspace_objects.filter(
        source_run=source_run, request__outside_candidate__number__isnull=False
    ).order_by("created_at")


def counts_as_attempt(fix_run: AgentFixRun) -> bool:
    """Whether an outside attempt uses one of its run's attempts: its change got a verdict,
    or it is still being checked. One that ended before any verdict on its change told its
    coding agent nothing, so it does not count, and its tree may be sent again. A static
    refusal ends with no improvement: that is the static check's verdict, so it counts.
    Reads the attempt's candidates, which an Epoch read prefetches."""
    return fix_run.state not in AgentFixRun.UNCHECKED_ENDINGS or any(
        candidate.verdict is not None for candidate in fix_run.candidates.all()
    )


def fix_runs_for_verdict(runs: QuerySet[AgentFixRun]) -> QuerySet[AgentFixRun]:
    """Slim queryset for the verdict poll: only the attempt, its source run (and
    environment for reader visibility), and its candidates."""
    return runs.select_related("source_run__environment").prefetch_related("candidates")


def used_attempts_queryset(source_run: HostedHarnessJob) -> QuerySet[AgentFixRun]:
    """Outside attempts and sandbox-free verify runs on ``source_run`` that use one of
    the baseline's attempts (``counts_as_attempt``), oldest first.

    Filters in SQL with ``EXISTS`` so unchecked retries are never loaded and no
    ``candidates`` prefetch runs.
    """
    has_verdict = AgentFixCandidate.no_workspace_objects.filter(
        fix_run_id=OuterRef("pk"),
        verdict__isnull=False,
    )
    return AgentFixRun.no_workspace_objects.filter(
        Q(request__outside_candidate__number__isnull=False)
        | Q(request__verify_change__number__isnull=False),
        ~Q(state__in=AgentFixRun.UNCHECKED_ENDINGS) | Exists(has_verdict),
        source_run=source_run,
    ).order_by("created_at", "id")


def used_attempts_count(
    source_run: HostedHarnessJob, *, limit: int = OUTSIDE_ATTEMPTS_MAX
) -> int:
    """Count used attempts up to ``limit`` with an ordered LIMIT/EXISTS query."""
    return used_attempts_queryset(source_run)[:limit].count()


def used_attempts(source_run: HostedHarnessJob) -> list[AgentFixRun]:
    """Every outside attempt and sandbox-free verify run on ``source_run`` that uses one
    of the baseline's attempts (counts_as_attempt), oldest first."""
    return list(used_attempts_queryset(source_run))


def attempts_used(
    attempts: int, *, reader: CodingAgentReader | None = None
) -> HostedHarnessError | None:
    """The refusal once a run has had all its outside attempts; None before. A coding
    agent (``reader``) is told a person must start the new run (PERSON_RUNS_AGAIN)."""
    if attempts < OUTSIDE_ATTEMPTS_MAX:
        return None
    then = (
        PERSON_RUNS_AGAIN
        if reader is not None
        else "Run the environment again, then fix the new run."
    )
    return HostedHarnessError(
        "fix_attempts_used",
        f"This run has had its {OUTSIDE_ATTEMPTS_MAX} attempts. {then}",
        status_code=409,
    )


# The cases a coding agent may read, by key: every other case is held back from it.
Readable = frozenset[str]


def readable_cases(
    source_run: HostedHarnessJob, *, reader: CodingAgentReader | None
) -> Readable | None:
    """The cases of the run the caller of an outside attempt's routes can read, or ``None``
    when it reads every case. An attempt holds back only the others, or its verdict would
    claim a check on cases its coding agent read.

    - A coding agent, its key or an MCP sign-in granted only its tools, reads only the
      cases its environment shows it (selectors/held_back.py): the set's ``seen_keys``.
      The set is the environment's, so every run of it and every read hold back the same
      cases, and a case is shown or held back before any read names it.
    - Any other caller can read every call of the run."""
    if reader is None:
        return None
    environment = source_run.environment
    if environment is None:
        raise HostedHarnessError(
            "fix_source_not_a_run", "Epoch starts from a run", status_code=422
        )
    return frozenset(require_held_back(environment).seen_keys)


def cases_readable(request: Any, environment: HostedHarnessJob) -> Readable | None:
    """The cases of ``environment`` a read by a coding agent may name (readable_cases), or
    ``None`` for a caller that reads every case. An environment with no suite version
    holds nothing back, so a coding agent reads none of its cases."""
    if coding_agent_reader(request) is None:
        return None
    chosen = read_held_back(environment)
    return frozenset(chosen.seen_keys) if chosen is not None else frozenset()


def previewed_readable(request: Any, environment: HostedHarnessJob) -> Readable | None:
    """cases_readable as it reads now, without marking any case as read: what a call
    that may still be refused reads its cases with first (read_then_mark)."""
    if coding_agent_reader(request) is None:
        return None
    chosen = preview_held_back(environment)
    return frozenset(chosen.seen_keys) if chosen is not None else frozenset()


def read_then_mark(
    request: Any,
    environment: HostedHarnessJob,
    read: Callable[[Readable | None], _Served],
) -> _Served:
    """``read`` served with cases_readable, read before any case is marked as read: a
    read refused, as when Observe cannot say which session a trace is in
    (tied_case_ids), marks nothing. Marked once it is read; when the marking changes
    the cases a coding agent may read, as a call between the two can, it is read again
    with those, and a refusal then rolls the marking back."""
    readable = previewed_readable(request, environment)
    served = read(readable)
    if readable is None:
        return served

    def _mark() -> _Served:
        with transaction.atomic():
            marked = cases_readable(request, environment)
            if marked != readable:
                return read(marked)
            return served

    return retry_on_deadlock(_mark)


def import_readable(
    request: Any,
    environment: HostedHarnessJob,
    evidence_import: EvidenceImport,
    *,
    traces: SessionTraces | None = None,
) -> Readable | None:
    """cases_readable for a read of ``evidence_import``. A coding agent reads each case
    of it but those held back, added or not. Each not added yet, one it made itself or
    a person's, joins the cases its environment shows it (require_held_back) before
    the read is served: no suite it is added to later holds it back, and no verdict
    claims a check on it. Its scenario key is set when the case is made
    (scenario_key_for), so the first read marks it: the create that made it, or a read
    of a person's import. Every case not added yet that holds the same evidence as one
    it reads, added or not, in any import (tied_case_ids, as the read hides them), is
    marked too: those stored by the time of the read. A case of the same evidence
    stored after it is not marked by this read. With no suite version nothing can be
    marked, so the read is refused.

    Every case is followed before any is marked: a read refused because Observe cannot
    say which session a trace is in marks nothing. ``traces`` keeps what Observe said
    for the rest of the request: the read that serves the import with the cases
    returned follows no case this one did not, so it never asks Observe again."""
    if coding_agent_reader(request) is None:
        return None
    if traces is None:
        traces = SessionTraces(environment.id)
    seen = frozenset(preview_required_held_back(environment).seen_keys)
    keys = _shown_keys(environment, evidence_import, seen, traces)

    if keys is None:
        # A completely hidden or empty import exposes nothing, even from the suite.
        return seen

    # Marked only now, as before: first every case it may read, then the cases the
    # read shows.
    def _mark() -> Readable:
        with transaction.atomic():
            marked = frozenset(require_held_back(environment).seen_keys)
            marked_keys = keys
            if marked != seen:
                # Changed since the preview, by another call: followed again with the
                # cases marked; a refusal now rolls the marking back.
                marked_keys = (
                    _shown_keys(environment, evidence_import, marked, traces) or []
                )
            return frozenset(require_held_back(environment, marked_keys).seen_keys)

    return retry_on_deadlock(_mark)


def resolve_import_readable(
    request: Any,
    environment: HostedHarnessJob,
    evidence_import: EvidenceImport,
    traces: SessionTraces,
) -> None:
    """Ask Observe now, into ``traces``, what import_readable of ``evidence_import``
    asks it, marking nothing: a call that stores something before it reads the import
    back is refused before it stores anything when Observe cannot say. A stop does
    not ask first: it is stored, and only its reply is refused. Without a suite
    version it asks nothing: import_readable refuses that read as before."""
    if coding_agent_reader(request) is None:
        return
    chosen = preview_held_back(environment)
    if chosen is None:
        return
    _shown_keys(environment, evidence_import, frozenset(chosen.seen_keys), traces)


def _shown_keys(
    environment: HostedHarnessJob,
    evidence_import: EvidenceImport,
    readable: Readable,
    traces: SessionTraces,
) -> list[str] | None:
    """None if nothing is shown. Otherwise return keys of pending cases
    shown to the agent and those holding the same evidence. An empty list
    means the visible cases have already been added."""
    # A case tied to a held-back one (a variant of its source, a repeat, a case
    # merged into it, the same source or conversation, or one of its traces read
    # under another kind) is never shown, so it is never marked either: marking it
    # would make it readable once it is added.
    hidden = unreadable_case_ids(environment.id, readable, traces=traces)
    # The read shows every case of the import but the hidden ones, added cases too.
    shown = tied_case_ids(
        environment.id, evidence_import.cases.all(), apart=hidden, traces=traces
    )
    if not shown:
        return None
    pending = EvidenceImportCase.no_workspace_objects.filter(id__in=shown).exclude(
        status=EvidenceImportCase.Status.ADDED
    )
    return [scenario_key_for(case) for case in pending.only("id")]


def epoch_cases(request: Mapping[str, Any], ran: Iterable[str]) -> set[str]:
    """Every case an Epoch's read can name: those its source run ``ran``, which its check
    runs' must-pass check guards, and each its ``request`` names."""
    parents = request.get("variation_parents") or {}
    return {
        *ran,
        *(request.get("target_scenario_keys") or []),
        *(request.get("protected_scenario_keys") or []),
        *(request.get("held_back_scenario_keys") or []),
        *parents,
        *parents.values(),
    }


def _held_from(scope: FixRequest, readable: Readable | None) -> FixRequest:
    """``scope`` holding back its targets its caller cannot read (``readable``), and
    protecting none of the other cases it cannot read. Refused when every target is
    held back, as the coding agent would have nothing to fix: only a coding agent reads
    this refusal, so it says a person must start the new run (PERSON_RUNS_AGAIN)."""
    if readable is None:
        return scope.model_copy(update={"held_back_scenario_keys": []})
    held = [key for key in scope.target_scenario_keys if key not in readable]
    if len(held) == len(scope.target_scenario_keys):
        raise HostedHarnessError(
            "fix_targets_held_back",
            "Every failing case of this run is held back from your coding agent, so it"
            f" has nothing to fix. {PERSON_RUNS_AGAIN}",
            status_code=422,
        )
    return scope.model_copy(
        update={
            "held_back_scenario_keys": held,
            "protected_scenario_keys": [
                key for key in scope.protected_scenario_keys if key in readable
            ],
        }
    )


def _attempt_scope(
    source_run: HostedHarnessJob,
    previous: AgentFixRun | None,
    readable: Readable | None,
    *,
    ran: list[LaunchScenario] | None = None,
    usage: dict[str, Any] | None = None,
    kind: AgentKind | None = None,
    version: AgentVersion | None = None,
) -> FixRequest:
    """The cases an outside attempt is checked on. A later attempt keeps the targets and
    protected cases of the one before it, so it reads that one's baseline again. The first
    takes the run's failing cases as targets and its passing ones as protected,
    SCENARIOS_MAX of each at most. Each attempt holds back the targets its caller cannot
    read (readable_cases, _held_from), so a caller that can read every case gets none
    held back. Its budget is sized by outside_attempt_request."""
    if previous is not None:
        agent = (
            (
                version.agent_definition
                if version is not None and version.id == previous.base_agent_version_id
                else None
            )
            or agent_for_version(previous.base_agent_version_id)
            or agent_for_environment(source_run.environment)
        )
        constraints = read_epoch_constraints(agent)
        prev_scope = FixRequest.model_validate(previous.request)
        merged_locked = merge_locked_paths(
            constraints.locked_paths, prev_scope.locked_paths
        )
        if merged_locked != prev_scope.locked_paths:
            prev_scope = prev_scope.model_copy(update={"locked_paths": merged_locked})
        return _held_from(prev_scope, readable)
    environment = source_run.environment
    if environment is None:
        raise HostedHarnessError(
            "fix_source_not_a_run", "Epoch starts from a run", status_code=422
        )
    seed = str(source_run.id)
    ran = scenario_results(source_run) if ran is None else ran
    by_scenario = _failing_cases(ran, seed)
    if not by_scenario:
        raise HostedHarnessError(
            "fix_targets_passed",
            "Nothing failed in this run, so there is nothing to fix. Pick a run with"
            " failing cases.",
            status_code=422,
        )
    usage = source_run_usage(source_run) if usage is None else usage
    seen = models_called(usage)
    targets = list(by_scenario)
    kind = agent_kind(environment) if kind is None else kind
    base_version_id = kind.base_version_id(source_run)
    agent = (
        (
            version.agent_definition
            if version is not None and version.id == base_version_id
            else None
        )
        or agent_for_version(base_version_id)
        or agent_for_environment(environment)
    )
    constraints = read_epoch_constraints(agent)
    allowed_surfaces = [one for one in constraints.surfaces if one in kind.surfaces]
    if not allowed_surfaces:
        raise HostedHarnessError(
            "epoch_wider_than_agent",
            "This agent's Constraints do not allow any changes.",
            status_code=400,
        )
    try:
        scope = FixRequest(
            target_scenario_keys=targets,
            protected_scenario_keys=_capped(
                [
                    one.key
                    for one in ran
                    if one.passed and (readable is None or one.key in readable)
                ],
                seed,
            ),
            failing_sub_goals=list(
                dict.fromkeys(name for names in by_scenario.values() for name in names)
            ),
            surfaces=allowed_surfaces,
            locked_paths=list(constraints.locked_paths),
            budget_usd=float(BUDGET_CREDITS_MAX),
            max_minutes=default_max_minutes(len(ran)),
            evidence=evidence_origins(environment, targets),
            allowed_models=seen,
            observes_models=bool(seen),
            meters_agent_cost=bool(usage),
            measured_automatically=bool(usage) and measured_automatically(source_run),
        )
    except ValidationError as exc:
        raise _scope_refused() from exc
    return _held_from(scope, readable)


def _failing_cases(ran: list[LaunchScenario], seed: str) -> dict[str, list[str]]:
    """The failing cases an outside attempt on a run targets, with the sub-goals each
    failed: SCENARIOS_MAX at most, picked by _capped. Its split holds back from these."""
    failing = set(_capped([one.key for one in ran if one.failing_sub_goals], seed))
    return {one.key: one.failing_sub_goals for one in ran if one.key in failing}


def run_held_back(source_run: HostedHarnessJob, ran: list[LaunchScenario]) -> set[str]:
    """Every case an Epoch on a run holds back, or might: of the run's failing cases
    ``ran`` (its scenario_results), split_held_back's sample (off any locked version,
    what a launch holds back there, held_back_keys: an earlier lock's test cases, cases
    earlier Epochs on this environment held back, and an environment-seeded sample of
    the rest), and the held-back cases of each Epoch and outside attempt on it already,
    whoever started it. While the run is still going, every failing case: the split
    changes as more cases fail.

    A run of a locked version reads as it did before earlier locks counted: only the
    sample is left out, so its failing test-split cases stay listed for a caller to
    name, and a launch holds back each one it names."""
    if source_run.state not in FINISHED_RUN_STATES:
        return {one.key for one in ran if one.failing_sub_goals}
    failing = _failing_cases(ran, str(source_run.id))
    seed = split_seed(source_run)
    if run_locked_version(source_run) is not None:
        held = set(split_held_back(seed, failing))
    else:
        history = environment_split_history(source_run.environment_id)
        held = set(held_back_keys(source_run, failing, None, history=history))
        held.update(history.carried)
    for request in AgentFixRun.no_workspace_objects.filter(
        source_run=source_run
    ).values_list("request", flat=True):
        held.update((request or {}).get("held_back_scenario_keys") or [])
    return held


def held_back_calls(execution: TestExecution, request: Any) -> frozenset[UUID]:
    """The calls of a run's test execution on cases the caller cannot read (cases_readable),
    and any call of the run that names no case: a coding agent's read leaves them all out.
    None for any other caller, or for an execution that is not a run of an environment."""
    if coding_agent_reader(request) is None:
        return frozenset()
    run = (
        HostedHarnessJob.no_workspace_objects.filter(test_execution=execution)
        .select_related("environment")
        .first()
    )
    if run is None or run.environment is None:
        return frozenset()
    readable = cases_readable(request, run.environment) or frozenset()
    cases = dict(
        HostedHarnessExecution.no_workspace_objects.filter(
            job=run, call_execution__isnull=False
        ).values_list("call_execution_id", "source_scenario__scenario_key")
    )
    return frozenset(
        call
        for call in CallExecution.no_workspace_objects.filter(
            test_execution=execution
        ).values_list("id", flat=True)
        if cases.get(call) is None or cases[call] not in readable
    )


def hidden_launch_options(options: LaunchOptions, held_back: set[str]) -> LaunchOptions:
    """A run's launch options with no held-back case (run_held_back, and for a coding agent
    every case it cannot read) in them: the read every caller but a person's signed-in
    session gets. With a case go its failed sub-goals, its place in the suggested targets
    and protected cases, and the list of the cases an Epoch would hold back (empty, as on
    a hidden Epoch read)."""
    suggested = options.suggested
    visible = [one for one in options.scenarios if one.key not in held_back]
    return options.model_copy(
        update={
            "held_back_scenario_keys": (
                None if options.held_back_scenario_keys is None else []
            ),
            "scenarios": visible,
            "excluded_without_sub_goal_count": sum(
                1
                for one in visible
                if one.passed is False and not one.failing_sub_goals
            ),
            "suggested": suggested.model_copy(
                update={
                    "target_scenario_keys": [
                        key
                        for key in suggested.target_scenario_keys
                        if key not in held_back
                    ],
                    "protected_scenario_keys": [
                        key
                        for key in suggested.protected_scenario_keys
                        if key not in held_back
                    ],
                }
            ),
        }
    )


def _capped(keys: list[str], seed: str) -> list[str]:
    """At most SCENARIOS_MAX of ``keys``, in the run's order: with more, the ones a stable
    hash of the run and the key picks, so every attempt on the run picks the same."""
    if len(keys) <= SCENARIOS_MAX:
        return keys
    ranked = sorted(
        keys, key=lambda key: sha256(f"{seed}:cap:{key}".encode()).hexdigest()
    )
    picked = set(ranked[:SCENARIOS_MAX])
    return [key for key in keys if key in picked]


def _scope_refused() -> HostedHarnessError:
    return HostedHarnessError(
        "fix_attempt_scope_invalid",
        "This run has more cases or models than an attempt can check. Run the"
        " environment on fewer scenarios, then fix the new run.",
        status_code=422,
    )


def outside_attempt_request(
    source_run: HostedHarnessJob,
    previous: AgentFixRun | None,
    *,
    number: int,
    summary: str,
    locked_paths: list[str] | None,
    budget_credits: Decimal | int | None,
    reader: CodingAgentReader | None,
) -> FixRequest:
    """The request of the next outside attempt on a run, sent by ``reader`` (None for a
    caller that reads every case). Its locked paths are the previous attempt's and
    ``locked_paths``: an attempt may lock more, never unlock. Its budget is
    attempt_budget_credits."""
    scope = _attempt_scope(
        source_run,
        previous,
        readable_cases(source_run, reader=reader),
    )
    environment = source_run.environment
    base_version_id = (
        previous.base_agent_version_id
        if previous
        else (
            agent_kind(environment).base_version_id(source_run) if environment else None
        )
    )
    agent = agent_for_version(base_version_id) or agent_for_environment(environment)
    constraints = read_epoch_constraints(agent)
    budget_credits = attempt_budget_credits(source_run, scope, previous, budget_credits)
    try:
        return FixRequest.model_validate(
            {
                **scope.model_dump(mode="json"),
                "locked_paths": merge_locked_paths(
                    constraints.locked_paths, scope.locked_paths, locked_paths
                ),
                "budget_usd": float(budget_credits),
                "outside_candidate": OutsideCandidate(
                    summary=summary, number=number, reader=reader
                ).model_dump(mode="json"),
            }
        )
    except ValidationError as exc:
        raise _scope_refused() from exc


def attempt_budget_credits(
    source_run: HostedHarnessJob,
    scope: FixRequest,
    previous: AgentFixRun | None,
    given: Decimal | int | None = None,
) -> Decimal | int:
    """An attempt's limit in credits. Left out, its worst-case hold with BUDGET_HEADROOM
    on top, since a check run holds its actual cost once that is more than the estimate,
    up to what an Epoch may use. Given, at least the hold, or the attempt's own check runs
    would be refused. An attempt whose hold is more than an Epoch may use is refused,
    never cut short."""
    hold_usd = outside_attempt_hold_usd(source_run, scope, previous)
    hold = max(1, math.ceil(hold_usd))
    if hold > BUDGET_CREDITS_MAX:
        raise HostedHarnessError(
            "fix_attempt_too_large",
            f"An attempt on this run could need {hold:,} credits, more than the"
            f" {BUDGET_CREDITS_MAX:,} credits an Epoch may use. Run the environment on"
            " fewer scenarios, then fix the new run.",
            status_code=422,
        )
    credits = (
        min(BUDGET_CREDITS_MAX, math.ceil(hold * BUDGET_HEADROOM))
        if given is None
        else given
    )
    if credits < hold_usd:
        raise HostedHarnessError(
            "fix_budget_below_hold",
            f"This attempt's check runs can hold up to {hold:,} credits. Give a budget"
            " of at least that, or leave it out to use the default.",
            status_code=422,
        )
    return credits


# An active-epoch lock delays submission, not reading: permanent brief refusals still win.
_ACTIVE_EPOCH_CODES = frozenset({"fix_run_active", "issue_epoch_measuring"})


def _launch_blocked(error: HostedHarnessError | None) -> LaunchBlocked | None:
    """Convert a ``HostedHarnessError`` into ``LaunchBlocked``, keeping ``cluster_id``."""
    if error is None:
        return None
    return LaunchBlocked(
        code=error.code,
        message=error.message,
        cluster_id=(error.details or {}).get("cluster_id"),
    )


def _agent_kind_or_none(environment: HostedHarnessJob | None) -> AgentKind | None:
    if environment is None:
        return None
    try:
        return agent_kind(environment)
    except HostedHarnessError:
        return None


def _ceil_rate_decimal(cost: Decimal, scenarios: int) -> Decimal:
    return (Decimal(cost) / Decimal(scenarios)).quantize(
        _MONEY_STEP, rounding=ROUND_CEILING
    )


def _org_epoch_quota_usage_fast(
    organization_id: UUID | str, *, now: datetime | None = None
) -> OrgEpochQuotaUsage:
    """Same quota usage figures as ``org_epoch_quota_usage`` without triggering
    ``with_spend()``'s ``_sql_per_execution()`` correlated SubPlan explosion.

    Closed runs only need billed ``fix_spent_usd`` (3 small indexed queries using a
    subquery instead of a Python IN list). Active runs precompute each run's exact
    1-step-back ``_sql_per_execution`` rate in 2 batched queries, then group by
    distinct rate and delegate ``committed_usd`` to ``with_spend`` with the
    precomputed ``per_execution_usd`` so eval holds, winner grading, and ``graded_for``
    stay a single source of truth."""
    ref_now = (now or timezone.now()).astimezone(UTC)
    month_start = ref_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    next_month_start = (
        month_start.replace(year=month_start.year + 1, month=1)
        if month_start.month == 12
        else month_start.replace(month=month_start.month + 1)
    )
    base = AgentFixRun.no_workspace_objects.filter(
        organization_id=organization_id, deleted=False
    )
    slot_counts = base.filter(
        ENGINE_SLOT_Q, state__in=AgentFixRun.ACTIVE_STATES
    ).aggregate(
        running=Count(
            "id",
            filter=Q(state__in=(AgentFixRun.State.RUNNING, AgentFixRun.State.STOPPING)),
        ),
        queued=Count("id", filter=Q(state=AgentFixRun.State.QUEUED)),
    )
    monthly_runs_used = base.filter(
        ENGINE_SLOT_Q,
        Q(failure__code__isnull=True) | ~Q(failure__code__in=PLATFORM_FAILURE_CODES),
        created_at__gte=month_start,
        created_at__lt=next_month_start,
        retried_from__isnull=True,
    ).count()

    money: DecimalField = DecimalField(max_digits=12, decimal_places=4)
    closed_qs = base.filter(
        created_at__gte=month_start, created_at__lt=next_month_start
    ).exclude(state__in=AgentFixRun.ACTIVE_STATES)
    closed_summary = closed_qs.aggregate(
        count=Count("id"),
        engine_spent=Coalesce(Sum("spent_usd"), Value(Decimal(0)), output_field=money),
    )
    if not closed_summary["count"]:
        closed_spend = Decimal(0)
    else:
        closed_ids = closed_qs.values("id")
        engine_spent = Decimal(closed_summary["engine_spent"] or 0)
        check_spent = HostedHarnessJob.no_workspace_objects.filter(
            fix_run_id__in=closed_ids, deleted=False
        ).aggregate(
            total=Coalesce(
                Sum(
                    Coalesce(F("fix_cost_usd"), Value(Decimal(0)))
                    + Case(
                        When(
                            graded_for__isnull=True,
                            then=F("fix_eval_cost_usd"),
                        ),
                        default=Value(Decimal(0)),
                        output_field=money,
                    )
                ),
                Value(Decimal(0)),
                output_field=money,
            )
        )["total"] or Decimal(0)
        adopted_spent = HostedHarnessJob.no_workspace_objects.filter(
            graded_for_id__in=closed_ids, deleted=False
        ).aggregate(
            total=Coalesce(
                Sum("fix_eval_cost_usd"), Value(Decimal(0)), output_field=money
            )
        )["total"] or Decimal(0)
        closed_spend = engine_spent + Decimal(check_spent) + Decimal(adopted_spent)

    active_runs = list(
        base.filter(state__in=AgentFixRun.ACTIVE_STATES)
        .select_related("source_run")
        .only(
            "id",
            "environment_id",
            "retried_from_id",
            "attempt_of_id",
            "source_run__deleted",
            "source_run__state",
            "source_run__fix_cost_usd",
            "source_run__scenario_count",
        )
    )
    active_spend = Decimal(0)
    if active_runs:
        text_floor = Decimal(
            str(settings.AGENT_FIX_WORST_CASE_USD_PER_EXECUTION)
        ).quantize(_MONEY_STEP, rounding=ROUND_CEILING)
        voice_floor = max(
            text_floor,
            Decimal(
                str(settings.AGENT_FIX_VOICE_WORST_CASE_USD_PER_EXECUTION)
            ).quantize(_MONEY_STEP, rounding=ROUND_CEILING),
        )
        active_env_ids = {run.environment_id for run in active_runs}
        voice_env_ids = set(
            _with_agent_type(
                HostedHarnessJob.no_workspace_objects.filter(id__in=active_env_ids)
            )
            .filter(Q(list_agent_type=AGENT_TYPE_VOICE))
            .values_list("id", flat=True)
        )
        # Match _sql_per_execution's exact 1-step-back lineage scope: pk | retried_from | attempt_of.
        lineage_ids = {
            fid
            for run in active_runs
            for fid in (run.id, run.retried_from_id, run.attempt_of_id)
            if fid is not None
        }
        max_check_rate: dict[UUID, Decimal] = {}
        for fid, cost, scenarios in HostedHarnessJob.no_workspace_objects.filter(
            fix_run_id__in=lineage_ids,
            state=HostedHarnessJob.State.COMPLETED,
            deleted=False,
            fix_cost_usd__gt=0,
            scenario_count__gt=0,
        ).values_list("fix_run_id", "fix_cost_usd", "scenario_count"):
            if fid is None or cost is None or not scenarios:
                continue
            rate = _ceil_rate_decimal(cost, scenarios)
            prev = max_check_rate.get(fid)
            if prev is None or rate > prev:
                max_check_rate[fid] = rate

        ids_by_rate: dict[Decimal, list[UUID]] = defaultdict(list)
        for run in active_runs:
            floor = voice_floor if run.environment_id in voice_env_ids else text_floor
            src = run.source_run
            if (
                src is not None
                and not src.deleted
                and src.state == HostedHarnessJob.State.COMPLETED
                and src.fix_cost_usd is not None
                and src.fix_cost_usd > 0
                and src.scenario_count
                and src.scenario_count > 0
            ):
                source_rate = _ceil_rate_decimal(src.fix_cost_usd, src.scenario_count)
            else:
                source_rate = Decimal(0)
            check_rate = max(
                (
                    max_check_rate.get(fid, Decimal(0))
                    for fid in (run.id, run.retried_from_id, run.attempt_of_id)
                    if fid is not None
                ),
                default=Decimal(0),
            )
            ids_by_rate[max(floor, source_rate, check_rate)].append(run.id)

        for rate, run_ids in ids_by_rate.items():
            for row in with_spend(
                base.filter(id__in=run_ids).only(
                    "id", "spent_usd", "request", "engine_notes"
                ),
                per_execution_usd=rate,
            ):
                committed = Decimal(getattr(row, "committed_usd", None) or 0)
                req_budget = Decimal(str((row.request or {}).get("budget_usd") or 0))
                active_spend += max(committed, req_budget)

    return OrgEpochQuotaUsage(
        running_count=int(slot_counts["running"] or 0),
        queued_count=int(slot_counts["queued"] or 0),
        monthly_runs_used=monthly_runs_used,
        monthly_spend_usd=closed_spend + active_spend,
    )


def _archive_file_paths(body: bytes) -> list[str]:
    """Sorted relative file paths in an agent tree tar.gz, applying the same size,
    entry-count, and path checks as ``archive_files`` without reading file bodies."""
    too_large = HostedHarnessError(
        "fix_tree_too_large",
        "the candidate's tree is over the size limit",
        status_code=413,
    )
    try:
        with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
            paths: set[str] = set()
            files_count = entries = size = 0
            for member in archive:
                entries += 1
                if member.isfile():
                    files_count += 1
                    size += member.size
                    paths.add(member.name.removeprefix("./").removeprefix("source/"))
                if over_tree_limits(files_count, size, entries):
                    raise too_large
    except (tarfile.TarError, EOFError, zlib.error, OSError) as exc:
        raise HostedHarnessError(
            "fix_tree_invalid", "the candidate's tree is not a tar.gz", status_code=400
        ) from exc
    if invalid := sorted(
        path
        for path in paths
        if any(part in ("", ".", "..") for part in path.split("/"))
    ):
        raise HostedHarnessError(
            "fix_tree_invalid",
            f"the tree has invalid paths: {', '.join(invalid[:10])}",
            status_code=400,
        )
    if not paths:
        raise HostedHarnessError(
            "fix_tree_empty", "the candidate's tree has no files", status_code=400
        )
    return sorted(paths)


def _source_archive_cache_key(source_run: HostedHarnessJob) -> str | None:
    """Tenant- and content-addressed cache key for an immutable source archive's
    validated file list after org/workspace/installation access checks; None when
    uncacheable."""
    source = (source_run.payload or {}).get("source")
    if not isinstance(source, Mapping):
        return None
    max_files = settings.AGENT_FIX_MAX_TREE_FILES
    max_bytes = settings.AGENT_FIX_MAX_TREE_BYTES
    org = str(source_run.organization_id)
    ws = str(source_run.workspace_id or "")
    src_kind = source.get("kind")
    if src_kind == "github":
        repository = str(source.get("repository") or "")
        pinned_commit = str(source.get("commit_sha") or "").lower()
        if not repository or not pinned_commit:
            return None
        installation_id = str(source.get("installation_id") or "")
        if source.get("visibility") == "private" and not installation_connected(
            organization_id=source_run.organization_id,
            workspace_id=source_run.workspace_id,
            installation_id=installation_id,
        ):
            return None
        archive = commit_archive_record(
            organization_id=source_run.organization_id,
            workspace_id=source_run.workspace_id,
            repository=repository,
            commit_sha=pinned_commit,
        )
        if archive is None or not archive.sha256:
            return None
        digest = sha256(
            f"{org}:{ws}:{installation_id}:{archive.sha256}".encode()
        ).hexdigest()[:32]
        return f"agent-fix:archive-files:v2:gh:{digest}:{max_files}:{max_bytes}"
    if src_kind == "archive":
        artifact_id = str(source.get("archive_artifact_id") or "")
        if not artifact_id:
            return None
        digest = sha256(f"{org}:{ws}:{artifact_id}".encode()).hexdigest()[:32]
        return f"agent-fix:archive-files:v2:up:{digest}:{max_files}:{max_bytes}"
    return None


def _source_archive_file_paths(
    source_run: HostedHarnessJob, *, kind: AgentKind | None
) -> list[str]:
    """Editable file paths for ``source_run``'s tree. Reuses Redis for immutable
    source archives so opening the brief avoids re-downloading and untarring S3."""
    cache_key: str | None = None
    if isinstance(kind, VersionedSourceAgent):
        cache_key = _source_archive_cache_key(source_run)
        if cache_key is not None:
            try:
                cached = cache.get(cache_key)
                if isinstance(cached, list) and all(
                    isinstance(item, str) for item in cached
                ):
                    return cached
            except CACHE_ERRORS:
                logger.warning("agent_fix_archive_files_cache_read_failed")
    paths = _archive_file_paths(run_source_archive(source_run))
    if cache_key is not None:
        try:
            cache.set(cache_key, paths, timeout=_ARCHIVE_FILES_CACHE_TTL)
        except CACHE_ERRORS:
            logger.warning("agent_fix_archive_files_cache_write_failed")
    return paths


def both_ends(text: str, limit: int) -> str:
    """``text`` cut in the middle to ``limit`` characters, most of them from its end:
    that is where a conversation mostly goes wrong."""
    if len(text) <= limit:
        return text
    mark = "\n[middle left out]\n"
    kept = max(0, limit - len(mark))
    head = kept // 4
    return f"{text[:head]}{mark}{text[len(text) - (kept - head) :]}"


def coding_agent_brief(
    source_run: HostedHarnessJob,
    *,
    reader: CodingAgentReader | None,
    mcp: bool = False,
) -> CodingAgentBrief:
    """What a person's own coding agent reads to fix a finished run, as ``reader`` (None
    for a caller that reads every case): its failing cases (never a held-back one), the
    agent's files, the rules, and how to submit. A run still going names no case: its
    failing cases change as more fail, and launch refuses it. ``mcp``: read through an MCP
    tool, so it says which tools to call, not commands, and keeps both ends of a long
    conversation."""
    environment = source_run.environment
    if environment is None:
        raise HostedHarnessError(
            "fix_source_not_a_run", "Epoch starts from a run", status_code=422
        )
    kind = _agent_kind_or_none(environment)
    version_id = (
        kind.base_version_id(source_run)
        if kind is not None
        else source_run.agent_version_id or environment.agent_version_id
    )
    version = (
        AgentVersion.no_workspace_objects.select_related(
            "agent_definition__epoch_constraints_record", "harness_runtime"
        )
        .filter(id=version_id)
        .first()
        if version_id is not None
        else None
    )
    ran = scenario_results(source_run)
    number = (
        HostedHarnessJob.no_workspace_objects.filter(id=source_run.id)
        .annotate(number=run_number())
        .values_list("number", flat=True)
        .first()
    )
    finished = source_run.state in FINISHED_RUN_STATES
    # Check cheap pre-usage blockers first (running source, non-code agent,
    # active Epoch, measuring issue Epoch) so quota SQL is skipped whenever
    # launch is already blocked earlier.
    raw_blocked = launch_blocker(source_run, usage=False, defer_tree=True)
    if raw_blocked is None:
        raw_blocked = usage_blocker(source_run)
    if raw_blocked is None:
        quota_limits = epoch_org_limits(str(source_run.organization_id))
        quota_usage = _org_epoch_quota_usage_fast(source_run.organization_id)
        raw_blocked = org_epoch_admission_blocker(
            source_run.organization_id,
            consume_rate=False,
            limits=quota_limits,
            usage=quota_usage,
        )
    if raw_blocked is None:
        raw_blocked = tree_blocker(source_run)

    all_verify = list(
        AgentFixRun.no_workspace_objects.filter(
            Q(request__outside_candidate__number__isnull=False)
            | Q(request__verify_change__number__isnull=False),
            source_run=source_run,
        )
        .order_by("created_at", "id")
        .prefetch_related("candidates")
    )
    attempts = [
        run
        for run in all_verify
        if ((run.request or {}).get("outside_candidate") or {}).get("number")
        is not None
    ]
    used = sum(1 for run in all_verify if counts_as_attempt(run))
    previous = attempts[-1] if attempts else None

    permanent: HostedHarnessError | None = None
    if raw_blocked is not None and raw_blocked.code in _ACTIVE_EPOCH_CODES:
        # launch_blocker stops at an active Epoch before usage_limit and tree_blocker;
        # check both now so a brief is not shown when launch itself is permanently blocked.
        permanent = usage_blocker(source_run) or tree_blocker(source_run)
        if permanent is not None:
            raw_blocked = permanent

    usage: dict[str, Any] | None = None
    usage_error: HostedHarnessError | None = None
    if permanent is None and (
        raw_blocked is None
        or (raw_blocked.code in _ACTIVE_EPOCH_CODES and finished and previous is None)
    ):
        try:
            usage = source_run_usage(source_run)
        except HostedHarnessError as exc:
            usage = {}
            usage_error = exc
            if raw_blocked is None:
                raw_blocked = exc

    if raw_blocked is None:
        raw_blocked = _source_run_result_blocker(ran, source_run=source_run)

    blocked = _launch_blocked(raw_blocked)
    attempts_refused = attempts_used(used, reader=reader)
    request, files = None, []
    try:
        if permanent is None:
            if finished:
                if usage_error is not None and previous is None:
                    raise usage_error
                request = _attempt_scope(
                    source_run,
                    previous,
                    readable_cases(source_run, reader=reader),
                    ran=ran,
                    usage=usage,
                    kind=kind,
                    version=version,
                )
                attempt_budget_credits(source_run, request, previous)
            if attempts_refused is None:
                files = _source_archive_file_paths(source_run, kind=kind)
    except HostedHarnessError as exc:
        if blocked is None or blocked.code in _ACTIVE_EPOCH_CODES:
            blocked = _launch_blocked(exc)
    if (
        blocked is None or blocked.code in _ACTIVE_EPOCH_CODES
    ) and attempts_refused is not None:
        blocked = _launch_blocked(attempts_refused)
    attempt_held_back = set(request.held_back_scenario_keys) if request else set()
    held_back = (
        attempt_held_back | run_held_back(source_run, ran)
        if request and reader is not None
        else attempt_held_back
    )
    scenarios = {one.key: one for one in ran}
    targets = [
        CodingAgentTarget(
            key=key,
            name=scenarios[key].name if key in scenarios else key,
            failing_sub_goals=scenarios[key].failing_sub_goals
            if key in scenarios
            else [],
        )
        for key in (request.target_scenario_keys if request else [])
        if key not in held_back
    ]
    brief_request = (
        request.model_copy(update={"held_back_scenario_keys": sorted(held_back)})
        if request and held_back != attempt_held_back
        else request
    )
    failures: list[CheckRecord] = []
    if brief_request and mcp:
        failures = source_failures(
            source_run,
            brief_request,
            clip=lambda text: both_ends(text, TRANSCRIPT_CHARS),
        )
    elif brief_request:
        failures = source_failures(source_run, brief_request)
    commit = base_commit(source_run)
    environment_version = (
        source_run.environment_version or environment.environment_version
    )
    source_run_info = LaunchSourceRun(
        id=str(source_run.test_execution_id),
        number=number,
        state=source_run.state,
        finished_at=source_run.terminal_at.isoformat()
        if source_run.terminal_at
        else None,
    )
    environment_info = LaunchEnvironment(
        id=str(environment.id),
        name=environment_name(environment),
        version=environment_version.version_number if environment_version else None,
    )
    return CodingAgentBrief(
        source_run=source_run_info,
        environment=environment_info,
        agent=agent_identity(version) if version else None,
        base_commit=commit,
        files=files,
        targets=targets,
        protected_scenario_keys=(
            [key for key in request.protected_scenario_keys if key not in held_back]
            if request
            else []
        ),
        locked_paths=request.locked_paths if request else [],
        failures=failures,
        attempts=OutsideAttempts(used=used, max=OUTSIDE_ATTEMPTS_MAX),
        blocked=blocked,
        instructions=_instructions(
            source_run_id=source_run_info.id,
            environment=environment_info.name,
            targets=targets,
            failures=failures,
            commit=commit,
            used=used,
            locked=request.locked_paths if request else [],
            held_back=bool(attempt_held_back) if request else None,
            mcp=mcp,
        ),
    )


def _instructions(
    *,
    source_run_id: str,
    environment: str,
    targets: list[CodingAgentTarget],
    failures: list[CheckRecord],
    commit: str,
    used: int,
    locked: list[str],
    held_back: bool | None,
    mcp: bool,
) -> str:
    """The brief as the prompt a coding agent follows, in markdown. It promises a check
    on cases the coding agent was not given only when the attempt holds some back, and
    says nothing of them when the brief has no attempt scope (``held_back`` is None). One
    read through ``mcp`` submits with MCP tools, never the CLI; it leaves each failure to
    the brief's ``failures``, so MCP never has to cut the rules out of a long prompt."""
    if mcp:
        return _mcp_instructions(
            source_run_id=source_run_id,
            environment=environment,
            commit=commit,
            used=used,
            held_back=held_back,
        )
    reasons = {
        record.scenario_key: {
            name: record.reasons.get(name, "")[:REASON_CHARS]
            for name, held in record.sub_goals.items()
            if held is False
        }
        for record in failures
    }
    lines = [
        f"# Fix the failed run on {environment}",
        "",
        "Future AGI ran your agent on its test cases, and the cases below failed. Change"
        " the agent so that they pass, and keep the cases that pass today passing. Future"
        " AGI then checks your change as an Epoch and gives a verdict.",
        "",
        "## What failed",
        "",
    ]
    for target in targets:
        lines.append(
            f"- **{target.name}** (`{target.key}`): did not meet"
            f" {', '.join(target.failing_sub_goals)}."
        )
        lines.extend(
            f"  - {name}: {why}"
            for name, why in reasons.get(target.key, {}).items()
            if why
        )
    lines += [
        "",
        "Each failed conversation is in the brief's `failures`. To read them, run"
        f" `fagi epoch brief --run {source_run_id} --json`.",
        "",
        "## Rules for your change",
        "",
        "- Change the agent's files that the brief lists in `files`. You can add new"
        " files. A file you leave out of the tree is deleted.",
        "- Do not change or delete a locked file. Future AGI refuses an attempt that does."
        + (
            f" Earlier attempts on this run locked: {', '.join(f'`{one}`' for one in locked)}."
            if locked
            else ""
        ),
        f"- Keep the change under {MAX_PATCH_BYTES // (1024 * 1024)} MB as a patch.",
    ]
    if commit:
        lines.append(f"- Start from commit `{commit}`. This is the commit the run ran.")
    else:
        lines.append(
            "- Work in a git working tree of the agent's files, and submit from it."
            " `fagi epoch submit` sends the files git tracks, and new files git would"
            " track."
        )
    lines += [
        "",
        "## Submit your fix",
        "",
        "```sh",
        f'fagi epoch submit --run {source_run_id} --summary "<what you changed and why>"',
        "fagi epoch verdict <attempt-id> --wait",
        "```",
        "",
        _attempts_left(used),
        "",
        "The command is `fagi`. To install it, run `npm install -g @future-agi/cli`.",
        "",
    ]
    if held_back is not None:
        lines += [
            "## Held-back cases",
            "",
            HELD_BACK_RULE if held_back else NONE_HELD_BACK,
            "",
        ]
    return "\n".join(lines)


def _attempts_left(used: int) -> str:
    left = max(0, OUTSIDE_ATTEMPTS_MAX - used)
    return (
        f"A run takes at most {OUTSIDE_ATTEMPTS_MAX} attempts. This run has {left} left."
        " Each attempt runs the agent on the run's cases and uses credits. A verdict can"
        " take tens of minutes."
    )


def _mcp_instructions(
    *,
    source_run_id: str,
    environment: str,
    commit: str,
    used: int,
    held_back: bool | None,
) -> str:
    base = (
        f" Start from commit `{commit}`, which the run ran, and send it as `base_commit`."
        if commit
        else ""
    )
    lines = [
        f"# Fix the failed run on {environment}",
        "",
        "The cases in `targets` failed. `failures` has why, and each conversation with its"
        " middle left out when it is long. Change the agent so that they pass, and keep"
        " the cases that pass today passing. Future AGI checks your change as an Epoch and"
        " gives a verdict. `failures_left_out` and `files_left_out` count what a long brief"
        " does not list.",
        "",
        "## Rules for your change",
        "",
        "- Change the agent's files that the brief lists in `files`, or add new ones."
        f"{base}",
        "- Send each file you change or add in full, and name each file you delete. A file"
        " you don't send stays as it is. Send the exact files you tested.",
        "- Do not change or delete a file in `locked_paths`: the attempt is refused.",
        "- Text files only. Keep the change under"
        f" {MAX_PATCH_BYTES // (1024 * 1024)} MB as a patch.",
        "",
        "## Submit your fix",
        "",
        f"Call `submit_epoch_attempt` with `source_run_id` `{source_run_id}`, a `summary`"
        " of what you changed and why, `files` (each path and full content) and"
        " `deleted_paths`. Then call `get_epoch_attempt_verdict` with the attempt's ID"
        " until it ends, and compare its `changed_files` with `git diff --numstat`.",
        "",
        _attempts_left(used),
    ]
    if held_back is not None:
        lines += ["", HELD_BACK_RULE if held_back else NONE_HELD_BACK]
    return "\n".join(lines)


def attempt_verdict(fix_run: AgentFixRun) -> AttemptVerdict:
    """An outside attempt's verdict as its coding agent reads it: the held-back, must-pass
    and repeats tiers by status only, and nothing on a case it cannot read. The engine's
    must-pass check guards every case of the run, so for a coding agent it keeps only the
    checks on a case it reads (readable_cases), and a tier's detail that names another
    case reads as blank."""
    request = FixRequest.model_validate(fix_run.request)
    if request.outside_candidate is None:
        raise HostedHarnessError("not_found", "Not found", status_code=404)
    hidden = set(request.held_back_scenario_keys)
    readable: Readable | None = None
    if (reader := request.outside_candidate.reader) is not None:
        run = fix_run.source_run
        # Without its run, nothing it names can be told readable.
        readable = (readable_cases(run, reader=reader) if run else None) or frozenset()
        ran = [one.key for one in scenario_results(run)] if run else []
        hidden |= epoch_cases(fix_run.request, ran) - readable
    candidate = next(iter(fix_run.candidates.all()), None)
    verdict = (candidate.verdict if candidate else None) or {}
    report = fix_run.report or {}
    step = fix_step(fix_run)
    summary = shown_summary(
        report,
        outside=True,
        candidates=int(candidate is not None),
        failure=fix_run.failure,
    )
    tiers = [
        AttemptTier.model_validate(hidden_tier(tier.model_dump(), hidden))
        for tier in (verdict_tiers(candidate) if candidate else [])
    ]
    regressions = verdict.get("must_pass_regressions") or []
    if static_refused(report, outside=True, candidates=int(candidate is not None)):
        tiers = [AttemptTier(name="static", status="failed", detail=summary)]
    return AttemptVerdict(
        id=str(fix_run.id),
        number=request.outside_candidate.number,
        state=fix_run.state,
        step=FixStep(step) if step else None,
        ending=report.get("ending"),
        failure=LaunchBlocked.model_validate(fix_run.failure)
        if fix_run.failure
        else None,
        summary=summary,
        tiers=tiers,
        counted=counts_as_attempt(fix_run),
        must_pass_regressions=hidden_checks(regressions, hidden)
        if readable is None
        else readable_checks(regressions, readable),
        patch_available=candidate is not None,
        pull_request_url=candidate.pull_request_url if candidate else "",
        changed_files=request.outside_candidate.changed_files,
    )


def static_refused(
    report: Mapping[str, Any], *, outside: bool, candidates: int
) -> bool:
    """Whether the static check refused an outside attempt's change. The engine sends no
    static result for it: a verify run's only candidate is uploaded once its static check
    passes, and a failed upload fails the run. So a verify run that ended with no
    improvement and uploaded no candidate is the static check's refusal, and no other."""
    return outside and candidates == 0 and report.get("ending") == Ending.NO_IMPROVEMENT


def shown_summary(
    report: Mapping[str, Any],
    *,
    outside: bool,
    candidates: int,
    failure: Mapping[str, Any] | None,
) -> str:
    """The engine's closing summary, for a reader not given the held-back cases. It joins
    every failed tier's detail, held-back ids and rates included, and a failed engine's
    is its own error text. So it is served only for a static refusal (static_refused).
    Any other ending reads as the platform's words for its failure
    (agent_fix_engine._ending_failure), or blank."""
    if static_refused(report, outside=outside, candidates=candidates):
        return str(report.get("summary") or "")
    return str((failure or {}).get("message") or "")


def hidden_checks(checks: Iterable[str], held_back: set[str]) -> list[str]:
    """Must-pass checks ("scenario key: check") without those on a held-back case."""
    return [
        check
        for check in checks
        if not any(check.startswith(f"{key}: ") for key in held_back)
    ]


def readable_checks(checks: Iterable[str], readable: Readable) -> list[str]:
    """Must-pass checks ("scenario key: check") on a case ``readable`` names: one on any
    other case, or on none, is left out."""
    return [
        check
        for check in checks
        if any(check.startswith(f"{key}: ") for key in readable)
    ]


def hidden_tier(tier: Mapping[str, Any], held_back: set[str]) -> dict[str, Any]:
    """A verdict tier, its detail and its parts' details kept only for FEEDBACK_TIERS, and
    only while none of them names a ``held_back`` case."""
    details = [tier.get("detail") or ""] + [
        part.get("detail") or "" for part in tier.get("parts") or []
    ]
    if tier["name"] in FEEDBACK_TIERS and not any(
        key in detail for key in held_back for detail in details
    ):
        return dict(tier)
    hidden = {**tier, "detail": ""}
    if "parts" in tier:
        hidden["parts"] = [{**part, "detail": ""} for part in tier["parts"]]
    return hidden


def hidden_verdict(verdict: Mapping[str, Any], held_back: set[str]) -> dict[str, Any]:
    """A candidate's verdict with no held-back case named in it. The reason joins tier
    details, so it is rebuilt from the tiers left; the held-back pass rate is a result
    on held-back cases, and they come back as a tier status only."""
    tiers = [hidden_tier(tier, held_back) for tier in verdict.get("tiers") or []]
    failed = [
        f"{tier['name']}: {tier['detail']}"
        if tier["name"] in FEEDBACK_TIERS and tier.get("detail")
        else f"{tier['name']}: failed"
        for tier in tiers
        if tier["status"] == "failed"
    ]
    accepted = "passed every tier" if verdict.get("accepted") else "not accepted"
    return {
        **verdict,
        "reason": "; ".join(failed) or accepted,
        "held_back_pass_rate": None,
        "must_pass_regressions": hidden_checks(
            verdict.get("must_pass_regressions") or [], held_back
        ),
        "must_pass_within_noise": hidden_checks(
            verdict.get("must_pass_within_noise") or [], held_back
        ),
        "tiers": tiers,
    }


def hidden_epoch(data: Mapping[str, Any], held_back: set[str]) -> dict[str, Any]:
    """An Epoch's read (AgentFixRunSerializer) with no held-back case named in it, every
    field kept: the read every caller but a person's signed-in session gets."""
    request = data["request"]
    report = data.get("report")
    # The detail read's names by key (AgentFixRunDetailSerializer); a list has none. A
    # variation is held back with the case it varies.
    parents = request["variation_parents"]
    names = (
        {
            "scenario_names": {
                key: name
                for key, name in data["scenario_names"].items()
                if key not in held_back and parents.get(key) not in held_back
            }
        }
        if "scenario_names" in data
        else {}
    )
    runs = (
        {"check_runs": _unlinked(data["check_runs"], held_back)}
        if "check_runs" in data
        else {}
    )
    return {
        **data,
        **names,
        **runs,
        "request": {
            **request,
            "target_scenario_keys": [
                key for key in request["target_scenario_keys"] if key not in held_back
            ],
            # A coding agent's unreadable cases (cases_readable) pass as often as not.
            "protected_scenario_keys": [
                key
                for key in request.get("protected_scenario_keys") or []
                if key not in held_back
            ],
            "held_back_scenario_keys": [],
            # The sub-goals that failed on every target, held-back ones included: one
            # only a held-back case failed would show what it tests.
            "failing_sub_goals": [] if held_back else request["failing_sub_goals"],
            # A variation is held back with the case it varies.
            "variation_parents": {
                key: parent
                for key, parent in request["variation_parents"].items()
                if key not in held_back and parent not in held_back
            },
        },
        "report": {
            **report,
            # A protected case can be one a coding agent cannot read (cases_readable).
            **(
                {
                    "flaky_protected": [
                        row
                        for row in report["flaky_protected"] or []
                        if str(row.get("key")) not in held_back
                    ]
                }
                if "flaky_protected" in report
                else {}
            ),
            "summary": shown_summary(
                report,
                outside=request.get("outside_candidate") is not None,
                candidates=len(data["candidates"]),
                failure=data.get("failure"),
            ),
        }
        if report
        else None,
        "candidates": [
            {
                **candidate,
                "verdict": hidden_verdict(candidate["verdict"], held_back)
                if candidate["verdict"]
                else None,
                "override": _hidden_override(candidate["override"], held_back),
                "check_runs": _unlinked(candidate["check_runs"], held_back),
            }
            for candidate in data["candidates"]
        ],
    }


def _unlinked(
    runs: list[Mapping[str, Any]], held_back: set[str]
) -> list[Mapping[str, Any]]:
    """An Epoch's check runs, with no way to their results when it holds a case back: a
    run that checked one leads to that case's calls, and the read can't tell which did."""
    if not held_back:
        return list(runs)
    return [{**run, "run_id": None, "test_execution_id": None} for run in runs]


def _hidden_override(
    override: Mapping[str, Any], held_back: set[str]
) -> dict[str, Any]:
    """A refused candidate's override, its held-back regressions left out. With only those
    left out it reads as not allowed: what it would ship over is not shown."""
    regressions = hidden_checks(override["regressions"], held_back)
    return {
        **override,
        "allowed": bool(override["allowed"] and regressions),
        "regressions": regressions,
    }
