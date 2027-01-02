"""Reads for "Fix my agent": the engine's brief, a check run's results, the run list."""

import heapq
import json
import math
import re
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from hashlib import sha256
from statistics import median
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, cast
from uuid import UUID

import structlog
from django.conf import settings
from django.core.cache import cache
from django.db.models import (
    BooleanField,
    Case,
    Count,
    DateTimeField,
    DecimalField,
    Exists,
    ExpressionWrapper,
    F,
    Func,
    IntegerField,
    Max,
    OuterRef,
    Prefetch,
    Q,
    QuerySet,
    Subquery,
    Sum,
    UUIDField,
    Value,
    When,
)
from django.db.models.fields.json import KT, KeyTransform
from django.db.models.functions import Cast, Coalesce, Greatest, Now
from django.db.models.lookups import Exact, GreaterThan, IsNull
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from simulate.constants.harness_environment import AGENT_TYPE_VOICE
from simulate.constants.hosted_harness import (
    EGRESS_BLOCKED,
    blocked_hosts_from,
    egress_blocked_message,
)
from simulate.models import (
    AgentFixCandidate,
    AgentFixEvalTopUp,
    AgentFixIssueJob,
    AgentFixRun,
    AgentVersion,
    CallExecution,
    HarnessAgentVersionRuntime,
    HarnessSuiteMember,
    HarnessSuiteVersion,
    HostedHarnessConversation,
    HostedHarnessConversationEvent,
    HostedHarnessConversationMessage,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessScenario,
    TestExecution,
)
from simulate.models.chat_message import ChatMessageModel
from simulate.models.harness_versioning import TaskSplit
from simulate.models.test_execution import CallTranscript
from simulate.pydantic_schemas.agent_fix import (
    BUDGET_CREDITS_MAX,
    DEFAULT_AGENT_BUDGET_CREDITS,
    DEFAULT_AGENT_SURFACES,
    HELD_BACK_SHARE,
    HELD_BACK_VERIFIED_MIN,
    MAX_MINUTES_MAX,
    SCENARIOS_MAX,
    VARIATIONS_PER_CASE,
    VARIATIONS_PER_CASE_MAX,
    AgentIdentity,
    CheckFailure,
    CheckRecord,
    CheckRunStatus,
    EngineBrief,
    EvalGrading,
    EvalReview,
    EvalWarning,
    FailureOwner,
    FixRequest,
    FixStep,
    InventoryScenario,
    LaunchBlocked,
    LaunchDefaults,
    LaunchEnvironment,
    LaunchLimits,
    LaunchOptions,
    LaunchOrgQuotas,
    LaunchScenario,
    LaunchSourceRun,
    LaunchSuggested,
    LaunchSurface,
    ShipPath,
    ShipReadiness,
    Surface,
    VariationsProgress,
    VerdictTier,
    VerdictTierPart,
    variations_per_case_for,
)
from simulate.pydantic_schemas.agent_fix import (
    model_key as model_key,
)
from simulate.selectors.agent_epoch_constraints import read_epoch_constraints
from simulate.selectors.environment_documents import version_contract
from simulate.selectors.evidence_import import evidence_origins
from simulate.selectors.runs import user_executions, user_runs
from simulate.services.agent_fix_agents import (
    AgentKind,
    agent_kind,
    not_editable,
    pickable_kind,
)
from simulate.services.agent_fix_tree import TreeCheck, run_tree, tree_blocker
from simulate.services.harness_environment import (
    _with_agent_type,
    agent_type,
    environment_menu,
    environment_name,
    filter_for_list,
)
from simulate.services.harness_evals import (
    runnable_eval_config_ids,
    runnable_eval_configs,
)
from simulate.services.harness_github import safe_repository, short_ref
from simulate.services.harness_usage import (
    EpochOrgLimits,
    check_epoch_start_rate,
    check_harness_action,
    credits_decimal,
    epoch_org_limits,
    shown_credits,
)
from simulate.services.hosted_harness import (
    HostedHarnessError,
    admitted_slots,
    launch_snapshot_digest,
    requested_scenario_keys,
    run_max_duration_seconds,
)
from simulate.services.hosted_harness_ingestion import (
    PROOF_EXCUSED_KEY,
    SUB_GOAL_PASSED,
    UNVERIFIED_KEY,
    UNVERIFIED_REASON,
    graded_call_receipt,
    has_stored_tool_calls_data,
    sub_goal_result,
    unverified_checks_as_captured,
)
from simulate.services.hosted_sandbox import sandbox_runtime_policy
from simulate.services.run_compare import REGRESSED, verdict
from simulate.services.run_limit_unit import shown_credit_places
from simulate.services.run_results_v3_scoring import (
    ERRORED_CALL_STATUSES,
    HARNESS_ERROR,
    HARNESS_INCONCLUSIVE,
    HARNESS_NO_SCORE,
    SKIPPED_EVAL_STATUSES,
    LiveEvals,
    judge_stored_eval,
    judged_by_required_evals,
    live_eval_specs,
)
from simulate.services.run_traces_v3 import CallUsage, run_traces_source, run_usage
from simulate.temporal.constants import (
    AGENT_FIX_VARIATIONS_RUN_GRACE_MINUTES,
    AGENT_FIX_VARIATIONS_WRITE_MINUTES,
)
from simulate.types import is_worker_subject
from simulate.utils.processing_outcomes import HARNESS_VERDICT_WITHHELD_KEY
from simulate.utils.verdicts import (
    eval_config_revision,
    is_current_verdict,
    is_pending_placeholder,
    is_sealed_verdict,
    stored_eval_revision,
)
from tracer.services.clickhouse.client import CHError

if TYPE_CHECKING:
    from simulate.services.harness_versioning.locked_versions import (
        LockedVersionSplits,
    )

logger = structlog.get_logger(__name__)

TRANSCRIPT_CHARS = 8000
# A lost model is skipped for this long after it was lost: a short outage may be over.
LOST_MODELS_SKIPPED_FOR = timedelta(hours=1)
FINISHED_RUN_STATES = {
    HostedHarnessJob.State.COMPLETED,
    HostedHarnessJob.State.FAILED,
    HostedHarnessJob.State.CANCELED,
}
# The fix's check run of the base version on its failing cases and their variations.
VARIATIONS_LABEL = "variations"


def sub_goal_names(raw: Any) -> list[str]:
    """Sub-goal names from an authored scenario, whichever shape it stored them in."""
    names = []
    for item in raw or []:
        name = item.get("name") if isinstance(item, Mapping) else item
        if name:
            names.append(str(name))
    return names


def written_variations(suite_version: HarnessSuiteVersion | None) -> dict[str, str]:
    """The variations a fix's builder wrote into the fix's private suite version, each
    with the failing case it varies; none on any other suite version."""
    if suite_version is None or suite_version.fix_run_id is None:
        return {}
    return dict((suite_version.documents or {}).get("variations") or {})


def _excused_for_key(
    frozen_excused: Mapping[str, Sequence[str]] | None,
    key: str,
    variation_parents: Mapping[str, str] | None = None,
) -> Sequence[str] | None:
    """Frozen proof-excused sub-goals for ``key``, inheriting its parent case's excused
    checks when ``key`` is a variation (private variation suites copy their parent's
    sub-goals and carry no suite-proof rows of their own); ``None`` when no frozen map
    was recorded on the request."""
    if frozen_excused is None:
        return None
    if key in frozen_excused:
        return frozen_excused[key]
    if variation_parents and (parent := variation_parents.get(key)):
        return frozen_excused.get(parent, ())
    return ()


def _keys_with_any_stored_tool_calls(
    rows: Iterable[tuple[Any, Any]],
) -> set[str]:
    """Return scenario keys where any row has stored tool calls."""
    return {
        key
        for key, provider_data in rows
        if key and has_stored_tool_calls_data(provider_data)
    }


def _stored_call_rows(source_run: HostedHarnessJob) -> Iterable[tuple[Any, Any, Any]]:
    """Each call of ``source_run`` as (scenario key, stored unverified checks, captured tool calls): only those
    two fields of its stored JSON are read, not the whole payload."""
    return (
        HostedHarnessExecution.no_workspace_objects.filter(job=source_run)
        .annotate(
            _unverified=KeyTransform(
                UNVERIFIED_KEY, F("call_execution__call_metadata")
            ),
            _tool_calls=KeyTransform(
                "tool_calls",
                KeyTransform("livekit", F("call_execution__provider_call_data")),
            ),
        )
        .values_list("source_scenario__scenario_key", "_unverified", "_tool_calls")
    )


def suite_excused_sub_goals(
    source_run: HostedHarnessJob,
    *,
    base_agent_version_id: Any = None,
    scan: "SourceRunScan | None" = None,
) -> dict[str, list[str]]:
    """Proof-excused sub-goals per scenario to freeze on a fix run at launch: union of
    ``UNVERIFIED_KEY`` stored on ``source_run``'s calls and the current suite proof on
    ``source_run``'s pinned suite and environment versions for the base agent version."""
    merged: dict[str, set[str]] = {}
    scanned_keys: set[str] = set()
    any_with_calls: set[str] = set()
    if scan is not None:
        scanned_keys.update(one.key for one in scan.scenarios)
        for key, scanned_names in scan.excused_by_key.items():
            if scanned_names:
                merged.setdefault(key, set()).update(scanned_names)
    else:
        for key, unverified, tool_calls in _stored_call_rows(source_run):
            if key:
                scanned_keys.add(key)
                if isinstance(tool_calls, list) and tool_calls:
                    any_with_calls.add(key)
            if key and isinstance(unverified, list):
                stored_names = [str(one) for one in unverified if one]
                if stored_names:
                    merged.setdefault(key, set()).update(stored_names)
    keys_to_query: set[str] = set() if scan is not None else set(scanned_keys)
    if source_run.suite_version_id:
        suite_keys = set(
            HarnessSuiteMember.no_workspace_objects.filter(
                suite_version_id=source_run.suite_version_id
            ).values_list("scenario_key", flat=True)
        )
        keys_to_query.update(
            suite_keys - scanned_keys if scan is not None else suite_keys
        )
    if (
        keys_to_query
        and source_run.suite_version_id
        and source_run.environment_version_id
    ):
        agent_version_id = base_agent_version_id or source_run.agent_version_id
        current, calls_only = unverified_checks_as_captured(
            source_run.suite_version_id,
            source_run.environment_version_id,
            keys_to_query,
            any_with_calls,
            agent_version_id=agent_version_id,
        )
        for key in keys_to_query:
            if key in merged:
                merged[key].difference_update(calls_only.get(key, ()))
            if current.get(key):
                merged.setdefault(key, set()).update(current[key])
    return {key: sorted(names) for key, names in sorted(merged.items()) if names}


def _fix_run_excused_sub_goals(
    fix_run: AgentFixRun,
    scenario_keys: Collection[str],
    *,
    request: FixRequest | None = None,
) -> dict[str, frozenset[str]]:
    """Proof-excused sub-goals per scenario for ``fix_run``: uses the map frozen on the
    fix's request (inheriting parent excusals for variations) when present, else falls
    back to the live proof on ``source_run``'s versions."""
    req = request if request is not None else FixRequest.model_validate(fix_run.request)
    keys = list(dict.fromkeys(scenario_keys))
    if not keys:
        return {}
    if req.excused_sub_goals is not None:
        out: dict[str, frozenset[str]] = {}
        for key in keys:
            excused = _excused_for_key(
                req.excused_sub_goals, key, req.variation_parents
            )
            if excused:
                out[key] = frozenset(excused)
        return out
    source_run = fix_run.source_run
    if source_run is None or not (
        source_run.suite_version_id and source_run.environment_version_id
    ):
        return {}
    lookup_keys = list(dict.fromkeys([*keys, *req.variation_parents.values()]))
    live, _ = unverified_checks_as_captured(
        source_run.suite_version_id,
        source_run.environment_version_id,
        lookup_keys,
        {
            key
            for key, _unverified, tool_calls in _stored_call_rows(source_run)
            if isinstance(tool_calls, list) and tool_calls
        },
        agent_version_id=fix_run.base_agent_version_id,
    )
    out = {}
    for key in keys:
        excused = _excused_for_key(live, key, req.variation_parents)
        if excused:
            out[key] = frozenset(excused)
    return out


def inventory(fix_run: AgentFixRun) -> list[InventoryScenario]:
    """Every scenario a check run may select: the fix's suite (the source run's pinned
    suite, or the fix's own when it wrote variations), or the environment's own
    scenarios when the source run was not pinned. A variation the base version passed is
    not a case of the fix, so it is left out. Sub-goals excused by the suite proof are
    omitted so the engine scores each scenario only on its verified checks (and leaves
    all-excused scenarios unscorable instead of running them into guaranteed errors)."""
    request = FixRequest.model_validate(fix_run.request)
    suite_version_id = fix_run.suite_version_id or (
        fix_run.source_run.suite_version_id if fix_run.source_run else None
    )
    if suite_version_id:
        kept = request.variation_parents
        dropped = set(written_variations(fix_run.suite_version)) - set(kept)
        members = list(
            HarnessSuiteMember.no_workspace_objects.filter(
                suite_version_id=suite_version_id
            )
            .exclude(scenario_key__in=dropped)
            .select_related("scenario")
            .order_by("number")
        )
        excused_by_key = _fix_run_excused_sub_goals(
            fix_run,
            [member.scenario_key for member in members],
            request=request,
        )
        return [
            _scenario(
                member.scenario_key,
                member.content or {},
                member.scenario,
                excused=excused_by_key.get(member.scenario_key, ()),
            )
            for member in members
        ]
    rows = list(
        HostedHarnessScenario.no_workspace_objects.filter(
            job_id=fix_run.environment_id
        ).order_by("number", "created_at")
    )
    return [
        _scenario(
            row.scenario_key,
            {},
            row,
            excused=_excused_for_key(
                request.excused_sub_goals, row.scenario_key, request.variation_parents
            )
            or (),
        )
        for row in rows
    ]


def _scenario(
    key: str,
    content: Mapping[str, Any],
    row: HostedHarnessScenario | None,
    *,
    excused: Collection[str] = (),
) -> InventoryScenario:
    def field(name: str) -> Any:
        return content.get(name) or (getattr(row, name, None) if row else None) or ""

    names = sub_goal_names(content.get("sub_goals") or getattr(row, "sub_goals", None))
    if excused:
        excused_set = set(excused)
        names = [name for name in names if name not in excused_set]
    return InventoryScenario(
        key=key,
        name=str(field("name")),
        tests=str(field("tests")),
        use_case=str(field("use_case")),
        sub_goals=names,
    )


def resume_segment(source: AgentFixRun | Mapping[str, Any] | None) -> int:
    """Segment counter for an in-place continued Epoch (0 on the initial segment)."""
    notes = source.engine_notes if isinstance(source, AgentFixRun) else source
    if not isinstance(notes, Mapping):
        return 0
    return int(notes.get("resume_segment") or 0)


def parse_note_datetime(notes: Mapping[str, Any] | None, key: str) -> datetime | None:
    """Read an ISO-8601 datetime from ``engine_notes``, normalized to aware UTC."""
    if not isinstance(notes, Mapping):
        return None
    raw = notes.get(key)
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def fix_deadline(fix_run: AgentFixRun) -> datetime:
    """When the fix (or current resumed segment) must have ended. While its
    first step writes variations, that step's own cap comes on top: the fix's minutes start
    once the step ends."""
    request = FixRequest.model_validate(fix_run.request)
    notes = fix_run.engine_notes if isinstance(fix_run.engine_notes, Mapping) else {}
    segment_minutes = notes.get("segment_max_minutes")
    minutes = (
        int(segment_minutes) if segment_minutes is not None else request.max_minutes
    )
    if request.variations_pending:
        minutes += variations_minutes(fix_run)
    if segment_minutes is not None or resume_segment(notes) > 0:
        anchor = (
            parse_note_datetime(notes, "segment_started_at")
            or parse_note_datetime(notes, "queued_at")
            or fix_run.started_at
            or fix_run.created_at
        )
    else:
        anchor = fix_run.started_at or fix_run.created_at
    return anchor + timedelta(minutes=minutes)


def variations_minutes(fix_run: AgentFixRun) -> int:
    """The time of a fix's first step: the builder's cap to write the variations, then the
    current version's run on the failing cases and their variations within that run's own
    time limit, and a grace for the run to start and report. Until the run exists, its
    limit is the one a run of every target and its variations would get."""
    run = (
        HostedHarnessJob.no_workspace_objects.filter(
            fix_run=fix_run, fix_label=VARIATIONS_LABEL
        )
        .order_by("-created_at")
        .only("payload")
        .first()
    )
    if run is not None:
        seconds = int(run.payload["runtime"]["max_duration_seconds"])
    else:
        request = FixRequest.model_validate(fix_run.request)
        targets = len(request.target_scenario_keys)
        seconds = run_max_duration_seconds(
            int(fix_run.environment.payload["runtime"]["max_duration_seconds"]),
            targets * (1 + request.variations_per_case),
        )
    return (
        AGENT_FIX_VARIATIONS_WRITE_MINUTES
        + -(-seconds // 60)
        + AGENT_FIX_VARIATIONS_RUN_GRACE_MINUTES
    )


_MAX_CAPACITY_WAIT_PAUSE_SECONDS = 6 * 60 * 60


def queue_deadline(fix_run: AgentFixRun) -> datetime | None:
    """When a fix still waiting for room fails, or None when queue waits have no cap.

    When ``AGENT_FIX_MAX_QUEUED_SECONDS`` is positive, a fix ahead may run its whole
    limit and end up to the grace after it, so a fix waits its own limit and the grace,
    or the queue setting when that is longer.
    """
    if settings.AGENT_FIX_MAX_QUEUED_SECONDS <= 0:
        return None
    notes = fix_run.engine_notes if isinstance(fix_run.engine_notes, Mapping) else {}
    segment_minutes = notes.get("segment_max_minutes")
    minutes = (
        int(segment_minutes)
        if segment_minutes is not None
        else FixRequest.model_validate(fix_run.request).max_minutes
    )
    wait = max(
        settings.AGENT_FIX_MAX_QUEUED_SECONDS,
        minutes * 60 + settings.AGENT_FIX_TOKEN_GRACE_SECONDS,
    )
    capacity_pause = float(notes.get("capacity_wait_seconds") or 0.0)
    started_raw = notes.get("capacity_wait_started_at")
    if isinstance(started_raw, str) and started_raw:
        started_at = parse_datetime(started_raw)
        if started_at is not None:
            capacity_pause += max(0.0, (timezone.now() - started_at).total_seconds())
    capacity_pause = min(max(0.0, capacity_pause), _MAX_CAPACITY_WAIT_PAUSE_SECONDS)
    anchor = parse_note_datetime(notes, "queued_at") or fix_run.created_at
    return anchor + timedelta(seconds=wait + capacity_pause)


def recent_lost_models(engine_notes: dict[str, Any] | None) -> dict[str, str]:
    """The fix's lost models, each with when it was lost, that were lost within
    LOST_MODELS_SKIPPED_FOR."""
    cutoff = timezone.now() - LOST_MODELS_SKIPPED_FOR
    lost = (engine_notes or {}).get("lost_models") or {}
    return {
        model: lost_at
        for model, lost_at in lost.items()
        if datetime.fromisoformat(lost_at) > cutoff
    }


def base_commit(source_run: HostedHarnessJob) -> str:
    """The commit a GitHub agent's run ran; "" for an uploaded agent."""
    source = (source_run.payload or {}).get("source") or {}
    return str(source.get("commit_sha") or "")


def engine_brief(fix_run: AgentFixRun) -> EngineBrief:
    if fix_run.source_run is None:
        raise HostedHarnessError(
            "fix_source_deleted",
            "the run this epoch started from was deleted",
            status_code=409,
        )
    request = FixRequest.model_validate(fix_run.request)
    notes = fix_run.engine_notes if isinstance(fix_run.engine_notes, Mapping) else {}
    raw_checkpoint = notes.get("_checkpoint")
    checkpoint = dict(raw_checkpoint) if isinstance(raw_checkpoint, Mapping) else None
    attempts_map = notes.get("_diagnostics_attempts")
    diag_count = len(attempts_map) if isinstance(attempts_map, Mapping) else 0
    launch = max(
        diag_count,
        resume_segment(notes),
        max(0, int(fix_run.sandbox_attempt or 0) - 1),
    )
    per_exec = effective_usd_per_execution(fix_run)
    return EngineBrief(
        fix_run_id=str(fix_run.id),
        environment_name=environment_name(fix_run.environment),
        base_agent_version_id=str(fix_run.base_agent_version_id),
        base_commit=base_commit(fix_run.source_run),
        request=request,
        inventory=inventory(fix_run),
        lost_models=list(recent_lost_models(fix_run.engine_notes)),
        last_attempt=fix_run.candidates.aggregate(last=Max("attempt"))["last"] or 0,
        committed_usd=float(committed_usd(fix_run, per_execution_usd=per_exec)),
        worst_case_usd_per_execution=float(per_exec),
        # Evals are reserved and capped only once a winner is graded, so Verify reserves
        # simulation cost alone — matching check-run budget admission.
        worst_case_usd_per_graded_execution=float(per_exec),
        deadline_at=fix_deadline(fix_run).isoformat(),
        source_failures=source_failures(
            fix_run.source_run, request, variations_run(fix_run)
        ),
        checkpoint=checkpoint,
        launch=launch,
    )


def variations_run(fix_run: AgentFixRun) -> HostedHarnessJob | None:
    """The base version's finished run on the fix's failing cases and their variations,
    which kept the variations it failed; a retry reads the one its failed fix finished."""
    return (
        HostedHarnessJob.no_workspace_objects.filter(
            fix_run_id__in=fix_lineage(fix_run),
            fix_label=VARIATIONS_LABEL,
            state=HostedHarnessJob.State.COMPLETED,
            deleted=False,
        )
        .order_by("-created_at")
        .first()
    )


def source_failures(
    source_run: HostedHarnessJob,
    request: FixRequest,
    variations_run: HostedHarnessJob | None = None,
    *,
    clip: Callable[[str], str] | None = None,
) -> list[CheckRecord]:
    """The source run's evidence on each target the engine searches: the first trial it
    judged in full that failed a sub-goal, as a check record. A variation's evidence is its
    trial in ``variations_run``, the run that kept it. The engine reads one such trial a
    scenario, so the brief holds at most one record for each. The held-back targets stay
    out, as they do from everything the engine reads. ``clip`` cuts each whole
    transcript instead of TRANSCRIPT_CHARS."""
    searched = set(request.target_scenario_keys) - set(request.held_back_scenario_keys)
    variations = searched & set(request.variation_parents)
    runs = Q(job=source_run, source_scenario__scenario_key__in=searched - variations)
    if variations_run is not None:
        runs |= Q(job=variations_run, source_scenario__scenario_key__in=variations)
    executions = list(
        HostedHarnessExecution.no_workspace_objects.filter(runs)
        .select_related("source_scenario", "call_execution")
        .order_by("trial_index", "execution_key")
    )
    frozen_excused = request.excused_sub_goals
    live_source_excused: dict[str, list[str]] = {}
    if frozen_excused is None:
        cases = [
            (
                request.variation_parents.get(
                    execution.source_scenario.scenario_key,
                    execution.source_scenario.scenario_key,
                ),
                execution.call_execution.provider_call_data,
            )
            for execution in executions
        ]
        live_source_excused, _ = unverified_checks_as_captured(
            source_run.suite_version_id,
            source_run.environment_version_id,
            [key for key, _ in cases],
            _keys_with_any_stored_tool_calls(cases),
            agent_version_id=getattr(source_run, "agent_version_id", None),
        )
    found: dict[str, tuple[Any, CheckRecord]] = {}
    for execution in executions:
        key = execution.source_scenario.scenario_key
        if frozen_excused is not None:
            allowed = _excused_for_key(frozen_excused, key, request.variation_parents)
            extra: Sequence[str] = allowed or ()
        else:
            allowed = None
            extra = (
                _excused_for_key(live_source_excused, key, request.variation_parents)
                or ()
            )
        receipt = _effective_receipt(execution.call_execution.call_metadata, extra)
        if key in found or not isinstance(receipt, Mapping):
            continue
        record = _record(
            key,
            execution.trial_index,
            receipt,
            "",
            allowed_excused=allowed,
            required_sub_goals=request.failing_sub_goals,
        )
        if record.status == "ok" and False in record.sub_goals.values():
            found[key] = (execution.call_execution_id, record)
    transcripts = _transcripts((call_id for call_id, _ in found.values()), clip=clip)
    return [
        record.model_copy(update={"transcript": transcripts.get(call_id, "")})
        for call_id, record in found.values()
    ]


def check_run_status(
    run: HostedHarnessJob, reader: AgentFixRun | None = None
) -> CheckRunStatus:
    """A check run's finished trials as engine records. A trial without a receipt yet is
    left out; ``finished`` says when no more will come. ``reader`` is the fix that reads
    it, when that is not the run's own: a retry reads the runs its failed fix finished,
    and its request and budget are what its engine works to."""
    reader = reader or run.fix_run
    if reader is None:
        raise HostedHarnessError(
            "fix_check_run_unknown",
            "this run is not an epoch's check run",
            status_code=404,
        )
    executions = list(
        HostedHarnessExecution.no_workspace_objects.filter(job=run)
        .select_related("source_scenario", "call_execution")
        .order_by("execution_key")
    )
    finished = run.state in FINISHED_RUN_STATES
    # The engine counts records while the run goes and reads them once it ends: the
    # transcripts, the heavy part, come only then.
    calls = [execution.call_execution for execution in executions]
    transcripts = _transcripts(call.id for call in calls) if finished else {}
    # Only a fix whose source run exported the agent's model calls reads its runs' spans.
    request = FixRequest.model_validate(reader.request)
    traced = request.observes_models or request.meters_agent_cost
    usage, unreadable = {}, False
    if finished and traced:
        try:
            usage = _read_usage(run)
        except (CHError, TimeoutError):
            logger.warning("agent_fix_span_read_failed", run=str(run.id), exc_info=True)
            unreadable = True
    latencies = _reply_latencies(calls) if finished else {}
    frozen_excused = request.excused_sub_goals
    records = []
    for execution in executions:
        key = execution.source_scenario.scenario_key
        allowed = _excused_for_key(frozen_excused, key, request.variation_parents)
        receipt = _effective_receipt(
            execution.call_execution.call_metadata, allowed or ()
        )
        if not isinstance(receipt, Mapping):
            continue
        records.append(
            _record(
                key,
                execution.trial_index,
                receipt,
                transcripts.get(execution.call_execution_id, ""),
                usage=usage.get(str(execution.call_execution_id)),
                reply_latency_ms=latencies.get(execution.call_execution_id),
                allowed_excused=allowed,
                required_sub_goals=request.failing_sub_goals,
            )
        )
    return CheckRunStatus(
        run_id=str(run.id),
        state=run.state,
        finished=finished,
        total=len(executions),
        failure=(
            check_failure(run.failure)
            if run.state == HostedHarnessJob.State.FAILED
            else None
        ),
        records=records,
        parallelism=ran_at(run, len(executions)) if finished else None,
        committed_usd=float(committed_usd(reader)),
        usage_unreadable=unreadable,
    )


def ran_at(run: HostedHarnessJob, trials: int | None = None) -> int:
    """The parallelism a run really had: what it was admitted at, less any degrade its last
    attempt recorded. Two arms are only comparable when these match. A run with fewer trials
    than its parallelism uses a world for each: that is no lower a parallelism, so it reads
    as what it asked for."""
    payload = run.payload or {}
    requested = (payload.get("runtime") or {}).get("parallelism") or 1
    clamped = (payload.get("metadata") or {}).get("parallelism_clamped") or {}
    admitted = clamped.get("admitted") or requested
    attempt = run.attempts.order_by("-attempt_number").first()
    ran = (attempt.effective_parallelism if attempt else None) or admitted
    if trials is None:
        trials = HostedHarnessExecution.no_workspace_objects.filter(job=run).count()
    return requested if ran >= min(requested, trials) else ran


# A plan's limit, or an allowlist block, is the user's to lift even though the platform/agent reports it.
_USER_FAILURE_CODES = frozenset({"usage_exhausted", EGRESS_BLOCKED})
# Certification reports every failure as the environment's. Ownership is decided
# strictly from the closed failure.cause stored at exit 78 rather than from the
# free-text message (which may include guest log output).
_CERTIFY_FAILED = "authoring_runtime_validation_failed"
_CERTIFY_PLATFORM_CAUSES = frozenset(
    {"dependency_not_ready_in_time", "chat_target_timeout"}
)
_CERTIFY_USER_CAUSES = frozenset({"chat_target_refused"})


def check_failure(failure: Mapping[str, Any] | None) -> CheckFailure | None:
    """A run's or a trial's failure, with who can fix it: the user for their environment
    (credentials, source, an agent that never came up) and their plan, else the platform."""
    if not isinstance(failure, Mapping):
        return None
    code = str(failure.get("code") or "unknown")
    message = (
        egress_blocked_message(blocked_hosts_from(failure))
        if code == EGRESS_BLOCKED
        else str(failure.get("message") or "")
    )
    user = failure.get("domain") == "environment" or code in _USER_FAILURE_CODES
    if code == _CERTIFY_FAILED:
        cause = str(failure.get("cause") or "")
        if cause in _CERTIFY_PLATFORM_CAUSES:
            user = False
        elif cause in _CERTIFY_USER_CAUSES or cause.startswith("agent_"):
            user = True
    return CheckFailure(
        owner=FailureOwner.USER if user else FailureOwner.OURS,
        code=code,
        message=message[:500],
    )


# What a trial failed on when no check of its did: a write the world committed twice, or another failure of the agent's.
REPEATED_WRITE = "committed_a_write_twice"
FAILED_BEYOND_CHECKS = "failed_beyond_its_checks"


def judged_sub_goals(receipt: Mapping[str, Any]) -> dict[str, bool | None]:
    """Each sub-goal and whether it held (None: undecided); a conversation the agent broke fails every undecided goal.
    Not applicable and inconclusive sub-goals are left out, and a trial that ended on a failure of ours judges none."""
    failure = (
        receipt.get("failure") if isinstance(receipt.get("failure"), Mapping) else None
    )
    if receipt.get("status") == "errored" and (
        failure is None or failure.get("domain") != "agent"
    ):
        return {}
    # A worker's own check is reported beside the task's verdict, never folded into it: it does not fail the scenario.
    checks = [
        one
        for one in receipt.get("sub_goals") or []
        if isinstance(one, Mapping) and not is_worker_subject(one.get("subject"))
    ]
    results = {
        str(one["name"]): sub_goal_result(dict(one))
        for one in checks
        if one.get("name")
    }
    judged = {
        name: SUB_GOAL_PASSED.get(result)
        for name, result in results.items()
        if result is None or result in SUB_GOAL_PASSED
    }
    if (receipt.get("failure") or {}).get("domain") == "agent":
        judged = {name: held is True for name, held in judged.items()}
    # A check never verified for this scenario is undecided: never the agent's pass, never its failure.
    judged.update(
        {name: None for name, result in results.items() if result == "unmeasured"}
    )
    # A trial graded failed with no check failing failed beyond its checks: the world committed a write twice.
    found = receipt.get("call")
    call: Mapping[str, Any] = found if isinstance(found, Mapping) else {}
    if (
        call.get("duplicate_commits") or receipt.get("status") == "failed"
    ) and False not in judged.values():
        judged[
            REPEATED_WRITE if call.get("duplicate_commits") else FAILED_BEYOND_CHECKS
        ] = False
    return {
        name: held if isinstance(held, bool) else None for name, held in judged.items()
    }


_SYNTHETIC_JUDGED_KEYS = frozenset({REPEATED_WRITE, FAILED_BEYOND_CHECKS})

# The simulated customer contradicted a fact fixed for them and nothing the contradiction cannot
# explain failed (ALK runs such a trial once more first): inconclusive, never counted.
OFF_SCRIPT = "caller_off_script"

UNVERIFIED_SOURCE_MESSAGE = (
    "Scenario checks in this run were not verified by the suite proof, so there are no"
    " verified failing checks for an epoch to fix. Validate the suite's checks and run"
    " it again."
)


def _off_script_failures(receipt: Mapping[str, Any]) -> dict[str, bool]:
    """The task checks an off-script trial found failed, to show beside it; ``{}`` for any other receipt.

    Shown, never counted: the record stays an error, so no pass rate or fix target reads them (TH-12811)."""
    failure = receipt.get("failure")
    if (
        receipt.get("status") != "errored"
        or not isinstance(failure, Mapping)
        or failure.get("code") != OFF_SCRIPT
    ):
        return {}
    return {
        str(one["name"]): False
        for one in receipt.get("sub_goals") or []
        if isinstance(one, Mapping)
        and one.get("name")
        and one.get("held") is False
        and not is_worker_subject(one.get("subject"))
    }


def _has_verified_sub_goal(judged: Mapping[str, bool | None]) -> bool:
    """Whether ``judged`` contains at least one decided authored sub-goal (excluding
    synthetic failure markers that cannot produce a passing verdict on a fixed agent)."""
    return any(
        isinstance(held, bool) and name not in _SYNTHETIC_JUDGED_KEYS
        for name, held in judged.items()
    )


def _proof_excused_sub_goals(receipt: Mapping[str, Any]) -> set[str]:
    """Task sub-goals structurally marked ``proof_excused`` by ``graded_sub_goals`` from
    the suite proof's ``excused`` list."""
    by_name = {
        str(one["name"]): one
        for one in receipt.get("sub_goals") or []
        if isinstance(one, Mapping)
        and one.get("name")
        and not is_worker_subject(one.get("subject"))
    }
    return {
        name
        for name, goal in by_name.items()
        if sub_goal_result(dict(goal)) == "unmeasured"
        and goal.get(PROOF_EXCUSED_KEY) is True
    }


def _all_checks_proof_excused(
    receipt: Mapping[str, Any], judged: Mapping[str, bool | None]
) -> bool:
    """Whether every authored judged check on ``receipt`` was masked by the suite proof's
    ``excused`` list, leaving zero verified authored checks to grade."""
    authored = {
        name: held
        for name, held in judged.items()
        if name not in _SYNTHETIC_JUDGED_KEYS
    }
    if not authored or any(isinstance(held, bool) for held in authored.values()):
        return False
    excused = _proof_excused_sub_goals(receipt)
    return bool(excused) and all(name in excused for name in authored)


def _record_error(
    receipt: Mapping[str, Any],
    judged: Mapping[str, bool | None],
    *,
    allowed_excused: Collection[str] | None = None,
    required_sub_goals: Collection[str] = (),
) -> str:
    """Why a trial's receipt is unusable as a judged check record, else ``""``.

    Sub-goals masked by the suite proof's ``excused`` list are dropped when at least one
    verified authored check decided the trial, so Epoch can grade scenarios whose remaining
    checks are verified (while run-level scoring still reads them ``no_score``). Any
    non-proof undecided check, any check newly excused beyond the epoch's frozen set (or
    named in ``required_sub_goals``), any non-agent failure, or an agent failure with no
    failing verified check fails closed.
    """
    failure = receipt.get("failure")
    if isinstance(failure, Mapping) and failure.get("code") == EGRESS_BLOCKED:
        return egress_blocked_message(blocked_hosts_from(failure))
    if (
        not judged
        and isinstance(failure, Mapping)
        and failure.get("code") == OFF_SCRIPT
    ):
        return "the simulated customer went off script, so the trial is inconclusive"
    if not judged:
        return f"the trial ended {receipt.get('status') or 'without a result'}"
    undecided = [name for name, held in judged.items() if not isinstance(held, bool)]
    if not undecided:
        return ""
    excused = _proof_excused_sub_goals(receipt)
    unexcused = [name for name in undecided if name not in excused]
    if unexcused:
        return f"the judge decided nothing on {', '.join(unexcused)}"
    if allowed_excused is not None:
        allowed_set = set(allowed_excused)
        unexpected = [name for name in undecided if name not in allowed_set]
        if unexpected:
            return (
                "checks required by this epoch are unverified by the suite proof: "
                f"{', '.join(unexpected)}"
            )
    elif required_sub_goals:
        required_set = set(required_sub_goals)
        unexpected = [name for name in undecided if name in required_set]
        if unexpected:
            return (
                "checks required by this epoch are unverified by the suite proof: "
                f"{', '.join(unexpected)}"
            )
    failure = receipt.get("failure")
    if isinstance(failure, Mapping) and failure:
        if failure.get("domain") != "agent":
            return f"the trial ended {receipt.get('status') or 'without a result'}"
        if False not in judged.values():
            return (
                "the trial ended on an agent failure with unverified checks: "
                f"{', '.join(undecided)}"
            )
    if _has_verified_sub_goal(judged):
        return ""
    return (
        "all checks on this scenario are unverified by the suite proof: "
        f"{', '.join(undecided)}"
    )


def _record(
    scenario_key: str,
    trial: int,
    receipt: Mapping[str, Any],
    transcript: str,
    *,
    usage: CallUsage | None = None,
    reply_latency_ms: float | None = None,
    allowed_excused: Collection[str] | None = None,
    required_sub_goals: Collection[str] = (),
) -> CheckRecord:
    checks = [one for one in receipt.get("sub_goals") or [] if isinstance(one, Mapping)]
    judged = judged_sub_goals(receipt)
    error = _record_error(
        receipt,
        judged,
        allowed_excused=allowed_excused,
        required_sub_goals=required_sub_goals,
    )
    failure = receipt.get("failure")
    # An agent that broke the conversation is judged, not excused.
    agent_broke_it = (
        isinstance(failure, Mapping)
        and failure.get("domain") == "agent"
        and failure.get("code") != EGRESS_BLOCKED
    )
    call = receipt.get("call")
    duration_ms = call.get("duration_ms") if isinstance(call, Mapping) else None
    if isinstance(duration_ms, bool) or not isinstance(duration_ms, (int, float)):
        # A stored receipt says nothing usable about its length.
        duration_ms = None
    return CheckRecord(
        scenario_key=scenario_key,
        trial=trial,
        status="error" if error else "ok",
        error=error,
        failure=check_failure(failure) if error and not agent_broke_it else None,
        sub_goals={
            name: held for name, held in judged.items() if isinstance(held, bool)
        }
        or _off_script_failures(receipt),
        reasons={
            str(one["name"]): str(one.get("reason") or "")
            for one in checks
            if one.get("name")
        },
        transcript=transcript,
        duration_s=duration_ms / 1000 if duration_ms is not None else None,
        models=usage.models if usage else [],
        spans_seen=usage.llm_spans if usage else 0,
        agent_cost_usd=usage.cost_usd if usage else None,
        unpriced_models=usage.unpriced_models if usage else [],
        instrumentation_partial=usage.partial if usage else False,
        reply_latency_ms=reply_latency_ms,
    )


def _read_usage(run: HostedHarnessJob) -> dict[str, CallUsage]:
    execution = run.test_execution
    if execution is None:
        return {}
    return run_usage(execution) or {}


def measured_automatically(run: HostedHarnessJob) -> bool:
    """Whether only the sandbox's own measuring could see the run's model calls: its agent
    names no tracing, so any span carries the model, tokens and timing, never a prompt or
    a reply."""
    execution = run.test_execution
    source = run_traces_source(execution) if execution is not None else None
    return source is not None and source.measured_automatically


def source_run_usage(source_run: HostedHarnessJob) -> dict[str, CallUsage]:
    """``_read_usage`` for the run a fix starts from, whose spans set what the fix can
    check for good. A read that fails refuses the launch, to be tried again: a fix
    frozen as untraced would never check what it could have."""
    try:
        return _read_usage(source_run)
    except (CHError, TimeoutError) as exc:
        logger.warning(
            "agent_fix_source_span_read_failed", run=str(source_run.id), exc_info=True
        )
        raise HostedHarnessError(
            "fix_traces_unreadable",
            "could not read this run's traces; try again",
            status_code=503,
            retryable=True,
        ) from exc


def models_called(usage: Mapping[str, CallUsage]) -> list[str]:
    return sorted({model for one in usage.values() for model in one.models})


def _first_time_ms(
    content: Any, *, observed: bool = False, text_only: bool = False
) -> int | None:
    """First timed item (or first timed text). Measure on the delivery clock,
    but keep the existing order on the display clock."""
    for item in content or []:
        if not isinstance(item, Mapping):
            continue
        if text_only and (item.get("kind") or not item.get("content")):
            continue
        at = item.get("start_time_ms")
        if observed:
            at = item.get("observed_start_time_ms", at)
        if isinstance(at, int):
            return at
    return None


def _reply_latencies(calls: Iterable[CallExecution]) -> dict[Any, float | None]:
    """Each call's reply latency in ms. A voice call has its agent's average latency. A
    chat has the median, over its user turns, of the time from the user's message to
    the agent's first text after it: a tool loop before the answer is time the user
    waits. An agent's greeting before any user turn, and a last user turn the agent
    never answered in text, have no reply."""
    latencies: dict[Any, float | None] = {}
    chats = []
    for call in calls:
        if call.simulation_call_type == CallExecution.SimulationCallType.TEXT:
            chats.append(call.id)
        else:
            latencies[call.id] = (
                float(call.avg_agent_latency_ms)
                if call.avg_agent_latency_ms is not None
                else None
            )
    turns: dict[Any, list[tuple[int | None, str, int | None]]] = defaultdict(list)
    messages = ChatMessageModel.no_workspace_objects.filter(
        call_execution_id__in=chats,
        role__in=[
            ChatMessageModel.RoleChoices.USER,
            ChatMessageModel.RoleChoices.ASSISTANT,
        ],
    ).order_by("call_execution_id", *ChatMessageModel.TRANSCRIPT_ORDER)
    for call_id, role, content in messages.values_list(
        "call_execution_id", "role", "content"
    ):
        measured_at = _first_time_ms(
            content,
            observed=True,
            text_only=role == ChatMessageModel.RoleChoices.ASSISTANT,
        )
        turns[call_id].append((_first_time_ms(content), role, measured_at))
    for call_id in chats:
        rows = turns[call_id]
        # If every turn was timed, use delivery order. Stable sort preserves the
        # stored conversation order for ties; incomplete clocks use it throughout.
        if all(at is not None for at, *_ in rows):
            rows.sort(key=lambda row: row[0] or 0)
        gaps = []
        asked: int | None = None
        waiting = False
        for _, role, measured_at in rows:
            if role == ChatMessageModel.RoleChoices.USER:
                asked, waiting = measured_at, True
                continue
            # Rows of tool calls alone keep the user waiting for the text.
            if not waiting or measured_at is None:
                continue
            if asked is not None and measured_at >= asked:
                gaps.append(measured_at - asked)
            waiting = False
        latencies[call_id] = float(median(gaps)) if gaps else None
    return latencies


# The engine's speaker for a chat row's role.
_CHAT_SPEAKERS = {
    ChatMessageModel.RoleChoices.USER: "user",
    ChatMessageModel.RoleChoices.ASSISTANT: "assistant",
    ChatMessageModel.RoleChoices.TOOL: "tool_call_result",
}
# Native chat may store an exchange at one time without receipt ordinals.
_USER_TURN_FIRST = Case(
    When(role=ChatMessageModel.RoleChoices.USER, then=Value(0)), default=Value(1)
)


def _transcripts(
    call_ids: Iterable[Any], *, clip: Callable[[str], str] | None = None
) -> dict[Any, str]:
    """Each call's conversation as "<role>: <text>" lines, the way the engine reads them: a
    voice call's CallTranscript rows, else a chat call's ChatMessage rows. The engine reads
    the first TRANSCRIPT_CHARS of each; ``clip`` cuts it another way."""
    ids = list(call_ids)
    lines: dict[Any, list[str]] = {}
    rows = CallTranscript.no_workspace_objects.filter(
        call_execution_id__in=ids
    ).order_by("call_execution_id", "start_time_ms", "created_at")
    for row in rows.values_list("call_execution_id", "speaker_role", "content"):
        lines.setdefault(row[0], []).append(f"{row[1]}: {row[2]}")
    if chats := [one for one in ids if one not in lines]:
        messages = ChatMessageModel.no_workspace_objects.filter(
            call_execution_id__in=chats
        ).order_by(
            "call_execution_id", "created_at", "receipt_ordinal", _USER_TURN_FIRST, "pk"
        )
        for call_id, *row in messages.values_list(
            "call_execution_id", "role", "messages", "content", "tool_calls"
        ):
            lines.setdefault(call_id, []).extend(_chat_lines(*row))
    cut = clip or (lambda text: text[:TRANSCRIPT_CHARS])
    return {call_id: cut("\n".join(turns)) for call_id, turns in lines.items()}


def _chat_lines(role: str, messages: Any, content: Any, tool_calls: Any) -> list[str]:
    """One chat row as transcript lines. Hosted chat folds an exchange's agent side into one
    row: each item is its text, a call it made (``tool_calls``) or a call's result
    (``tool_call_result``), in order. A text with calls is followed by a line of them."""
    speaker = _CHAT_SPEAKERS.get(role, "unknown")
    items = [item for item in content or [] if isinstance(item, Mapping)] or [
        {"content": text} for text in messages or []
    ]
    lines = []
    for item in items:
        text = str(item.get("content") or "")
        if item.get("kind") in ("tool_calls", "tool_call_result"):
            lines.append(f"{item['kind']}: {text}")
            continue
        if text:
            lines.append(f"{speaker}: {text}")
        if item.get("tool_calls"):
            lines.append(f"tool_calls: {_calls_json(item['tool_calls'])}")
    if tool_calls:
        lines.append(f"tool_calls: {_calls_json(tool_calls)}")
    return lines


def _calls_json(calls: Any) -> str:
    """Tool calls as compact JSON of their names and arguments, from either the OpenAI
    shape (``function.name``, arguments as a JSON string) or a flat one."""
    named = []
    for call in calls if isinstance(calls, list) else []:
        if not isinstance(call, Mapping):
            continue
        function = call.get("function")
        function = function if isinstance(function, Mapping) else call
        arguments = function.get("arguments")
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except ValueError:
                # Arguments that are not JSON are shown as the model sent them.
                pass
        named.append({"name": function.get("name"), "arguments": arguments})
    return json.dumps(named, separators=(",", ":"), ensure_ascii=False, default=str)


def _eval_outcome(
    eval_outputs: Any,
    live_evals: LiveEvals,
    *,
    required_ids: frozenset[str],
    use_required: bool,
) -> str | None:
    """Platform-eval verdict for one call execution: ``"failed"`` when any governing
    live eval failed, ``"error"`` when none failed but one errored or a required
    eval was skipped, else ``None``."""
    if not live_evals or not isinstance(eval_outputs, Mapping):
        return None
    has_error = False
    for eval_id, eval_data in eval_outputs.items():
        key = str(eval_id)
        live = live_evals.get(key)
        if live is None:
            continue
        if use_required and key not in required_ids:
            continue
        judgement = judge_stored_eval(eval_data, live.spec)
        if judgement.outcome == "failed":
            return "failed"
        if judgement.outcome == "error" or (
            use_required
            and isinstance(eval_data, Mapping)
            and str(eval_data.get("status") or "").strip().lower()
            in SKIPPED_EVAL_STATUSES
        ):
            has_error = True
    return "error" if has_error else None


def _execution_errored(execution: HostedHarnessExecution, receipt: Any) -> bool:
    """Whether a trial ended on a non-agent error before it could be graded."""
    failure = (
        receipt.get("failure")
        if isinstance(receipt, Mapping) and isinstance(receipt.get("failure"), Mapping)
        else None
    )
    agent_failed = failure is not None and failure.get("domain") == "agent"
    call_status = str(execution.call_execution.status or "").strip().lower()
    if call_status in ERRORED_CALL_STATUSES and not agent_failed:
        return True
    metadata = execution.call_execution.call_metadata
    harness_status = (
        str(metadata.get("harness_outcome_status") or "").strip().lower()
        if isinstance(metadata, Mapping)
        else ""
    )
    if harness_status in HARNESS_ERROR and not agent_failed:
        return True
    receipt_status = (
        str(receipt.get("status") or "").strip().lower()
        if isinstance(receipt, Mapping)
        else ""
    )
    return receipt_status in HARNESS_ERROR and not agent_failed


@dataclass(frozen=True)
class SourceRunScan:
    """Single-pass summary of a finished source run's scenario results, execution errors,
    and suite-proof excusal state."""

    scenarios: list[LaunchScenario]
    has_errored: bool
    all_excused_keys: frozenset[str]
    proof_unjudged_keys: frozenset[str]
    excused_by_key: dict[str, tuple[str, ...]]


def _unverified_check_names(metadata: Any) -> Collection[str]:
    if not isinstance(metadata, Mapping):
        return ()
    raw = metadata.get(UNVERIFIED_KEY)
    return raw if isinstance(raw, (list, tuple, set, frozenset)) else ()


def _trial_passed_with_excused_checks(
    receipt: Mapping[str, Any] | None,
    judged: Mapping[str, bool | None],
    receipt_status: str,
    unverified_names: Collection[str],
) -> bool:
    """Whether a trial whose graded receipt read ``no_score`` solely because the
    suite proof excused some checks still passed on every verified check."""
    if (
        receipt is None
        or receipt_status != "no_score"
        or receipt.get("failure")
        or not any(held is True for held in judged.values())
    ):
        return False
    if not all(
        isinstance(ev, Mapping)
        and ev.get("passed") is True
        and not ev.get("grading_error")
        for ev in receipt.get("evaluations") or ()
    ):
        return False
    unverified_set = {str(name) for name in unverified_names if name}
    excused = {
        str(one["name"])
        for one in receipt.get("sub_goals") or ()
        if isinstance(one, Mapping)
        and one.get("name")
        and str(one["name"]) in unverified_set
        and not is_worker_subject(one.get("subject"))
        and sub_goal_result(dict(one)) == "unmeasured"
        and one.get("reason") == UNVERIFIED_REASON
    }
    return bool(excused) and all(
        name in excused for name, held in judged.items() if held is None
    )


def _effective_receipt(
    metadata: Any,
    extra_unverified: Sequence[str] = (),
) -> Any:
    """A call's receipt graded with both its stored unverified checks and any additional
    proof-excused checks (from a live suite proof or the epoch's frozen excused set)."""
    if not extra_unverified or not isinstance(metadata, dict):
        return graded_call_receipt(metadata)
    stored = metadata.get(UNVERIFIED_KEY)
    stored_list = list(stored) if isinstance(stored, (list, tuple)) else []
    merged = list(dict.fromkeys([*stored_list, *extra_unverified]))
    return graded_call_receipt({**metadata, UNVERIFIED_KEY: merged})


def source_run_scan(
    source_run: HostedHarnessJob,
    *,
    agent_version_id: Any = None,
) -> SourceRunScan:
    """Scan ``source_run``'s executions once to derive per-scenario launch verdicts,
    error presence, all-excused scenarios, proof-only unjudged scenarios, and effective
    excused checks per scenario."""
    from simulate.services.run_reliability_v3 import scenario_result

    executions = list(
        HostedHarnessExecution.no_workspace_objects.filter(job=source_run)
        .select_related("call_execution", "source_scenario")
        .order_by("source_scenario__number", "source_scenario__scenario_key")
    )
    current_unverified, calls_only = unverified_checks_as_captured(
        source_run.suite_version_id,
        source_run.environment_version_id,
        [execution.source_scenario.scenario_key for execution in executions],
        _keys_with_any_stored_tool_calls(
            (
                execution.source_scenario.scenario_key,
                execution.call_execution.provider_call_data
                if execution.call_execution is not None
                else None,
            )
            for execution in executions
        ),
        agent_version_id=agent_version_id
        or getattr(source_run, "agent_version_id", None),
    )
    live_evals = (
        live_eval_specs(source_run.run_test_id)
        if source_run.run_test_id is not None
        else LiveEvals()
    )
    required_eval_ids = live_evals.required_ids()
    use_required_evals = judged_by_required_evals(required_eval_ids)
    results: dict[str, LaunchScenario] = {}
    outcomes: dict[str, list[str | None]] = defaultdict(list)
    excused_sets: dict[str, set[str]] = {}
    has_errored = False
    saw_decided: set[str] = set()
    saw_all_excused: set[str] = set()
    saw_unexcused_undecided: set[str] = set()
    saw_proof_excused: set[str] = set()
    disqualified_proof_unjudged: set[str] = set()
    for execution in executions:
        scenario = execution.source_scenario
        key = scenario.scenario_key
        result = results.setdefault(
            key,
            LaunchScenario(
                key=key,
                name=scenario.name or key,
                passed=None,
                failing_sub_goals=[],
            ),
        )
        metadata = execution.call_execution.call_metadata
        current_for_key = current_unverified.get(key, ())
        if current_for_key:
            excused_sets.setdefault(key, set()).update(current_for_key)
        if isinstance(metadata, Mapping):
            stored_unverified = metadata.get(UNVERIFIED_KEY)
            if isinstance(stored_unverified, (list, tuple)):
                stored_names = [
                    str(one)
                    for one in stored_unverified
                    if one and str(one) not in calls_only.get(key, ())
                ]
                if stored_names:
                    excused_sets.setdefault(key, set()).update(stored_names)
        receipt = _effective_receipt(metadata, current_for_key)
        receipt_map: Mapping[str, Any] | None = (
            receipt if isinstance(receipt, Mapping) else None
        )
        judged = judged_sub_goals(receipt_map) if receipt_map is not None else {}
        for name, held in judged.items():
            if held is False and name not in result.failing_sub_goals:
                result.failing_sub_goals.append(name)
        errored = _execution_errored(execution, receipt)
        has_errored = has_errored or errored
        eval_outcome = _eval_outcome(
            execution.call_execution.eval_outputs,
            live_evals,
            required_ids=required_eval_ids,
            use_required=use_required_evals,
        )
        if not isinstance(receipt, Mapping) or not judged:
            disqualified_proof_unjudged.add(key)
        else:
            undecided = [
                name for name, held in judged.items() if not isinstance(held, bool)
            ]
            excused = _proof_excused_sub_goals(receipt) if undecided else set()
            has_unexcused = any(name not in excused for name in undecided)
            if has_unexcused:
                saw_unexcused_undecided.add(key)
                disqualified_proof_unjudged.add(key)
            elif undecided:
                saw_proof_excused.add(key)
            if _has_verified_sub_goal(judged):
                saw_decided.add(key)
            elif _all_checks_proof_excused(receipt, judged):
                saw_all_excused.add(key)
        receipt_status = (
            str(receipt.get("status") or "").strip().lower()
            if isinstance(receipt, Mapping)
            else ""
        )
        if False in judged.values() or eval_outcome == "failed":
            trial_outcome: str | None = "failed"
        elif (
            errored
            or not judged
            or receipt_status in HARNESS_INCONCLUSIVE
            or eval_outcome == "error"
        ):
            trial_outcome = None
        elif (None in judged.values() or receipt_status in HARNESS_NO_SCORE) and (
            use_required_evals
            or not _trial_passed_with_excused_checks(
                receipt_map,
                judged,
                receipt_status,
                (*_unverified_check_names(metadata), *current_for_key),
            )
        ):
            trial_outcome = None
        else:
            trial_outcome = "passed"
        outcomes[key].append(trial_outcome)
    all_excused_keys = frozenset(
        saw_all_excused - saw_decided - saw_unexcused_undecided
    )
    for key, result in results.items():
        verdict = scenario_result(outcomes[key])
        result.passed = None if verdict == "not_scored" else verdict == "passed"
        result.trial_outcomes = outcomes[key]
        if key in all_excused_keys:
            # All authored checks are proof-excused; synthetic markers like
            # duplicate_commits cannot be verified on a fixed agent, so never suggest
            # this scenario as a target.
            result.failing_sub_goals = []
    return SourceRunScan(
        scenarios=list(results.values()),
        has_errored=has_errored,
        all_excused_keys=all_excused_keys,
        proof_unjudged_keys=frozenset(saw_proof_excused - disqualified_proof_unjudged),
        excused_by_key={
            key: tuple(sorted(names))
            for key, names in sorted(excused_sets.items())
            if names
        },
    )


def scenario_results(source_run: HostedHarnessJob) -> list[LaunchScenario]:
    """Each scenario of a finished run with its failing sub-goals and overall verdict
    (incorporating governing platform evals and unmeasured/errored trials), in the
    suite's order. ``passed`` is the scenario's result over its trials
    (``scenario_result``): None when nothing of it was judged."""
    return source_run_scan(source_run).scenarios


def unverified_only_scenario_keys(
    source_run: HostedHarnessJob,
    scenario_keys: Collection[str] | None = None,
) -> set[str]:
    """Scenarios in ``source_run`` whose graded checks are all masked by the suite
    proof's ``excused`` list, leaving zero verified checks for an Epoch check run."""
    if scenario_keys is not None and not scenario_keys:
        return set()
    all_excused = source_run_scan(source_run).all_excused_keys
    if scenario_keys is None:
        return set(all_excused)
    wanted = set(scenario_keys)
    return {key for key in all_excused if key in wanted}


def _source_run_result_blocker(
    scenarios: Sequence[LaunchScenario],
    *,
    source_run: HostedHarnessJob,
) -> HostedHarnessError | None:
    """When a finished run has no failing scenario checks to target, explain why if
    scenarios failed only on platform evals, errored, or went unjudged; None when every
    scenario genuinely passed (or the run had no scenarios)."""
    if not scenarios or any(one.failing_sub_goals for one in scenarios):
        return None
    if all(one.passed is True for one in scenarios):
        return None
    scan = source_run_scan(source_run)
    has_errored = scan.has_errored
    if all(one.key in scan.all_excused_keys for one in scenarios):
        return HostedHarnessError(
            "fix_source_unverified_checks",
            UNVERIFIED_SOURCE_MESSAGE,
            status_code=422,
        )
    if any(one.passed is False for one in scenarios):
        message = (
            "Scenarios in this run failed only on platform evals (and some errored"
            " before grading), not scenario checks, so an epoch has no failing checks"
            " to fix. Add or tighten scenario checks and run again."
            if has_errored
            else "Scenarios in this run failed only on platform evals, not scenario"
            " checks, so an epoch has no failing checks to fix. Add or tighten scenario"
            " checks and run again."
        )
        return HostedHarnessError(
            "fix_source_eval_only_failures",
            message,
            status_code=422,
        )
    if has_errored:
        message = (
            "Every scenario in this run errored before it could be graded, so there"
            " are no failures to fix. Check the run's errors and run it again."
            if all(one.passed is None for one in scenarios)
            else "No scenarios failed in this run, and some errored before they could"
            " be graded. Check the run's errors and run it again."
        )
        return HostedHarnessError("fix_source_errored", message, status_code=422)
    unjudged_keys = {one.key for one in scenarios if one.passed is None}
    if unjudged_keys and unjudged_keys <= scan.proof_unjudged_keys:
        return HostedHarnessError(
            "fix_source_unverified_checks",
            UNVERIFIED_SOURCE_MESSAGE,
            status_code=422,
        )
    return HostedHarnessError(
        "fix_source_unjudged",
        "No scenarios in this run were graded with a pass or fail, so there are no"
        " failures to fix. Run it again once grading works.",
        status_code=422,
    )


# A check run whose TestExecution ended: its evals are not grading, and a winner's grading
# moves it back to evaluating until they are.
_SETTLED_RUN_STATUSES = (
    TestExecution.ExecutionStatus.COMPLETED,
    TestExecution.ExecutionStatus.FAILED,
    TestExecution.ExecutionStatus.CANCELLED,
)


def _worst_case(evals: Any) -> Any:
    """What one execution of a check run may cost: its simulation, and each billed eval a
    winner's grading may run on it. ``evals`` is a count or an expression of one."""
    return Decimal(settings.AGENT_FIX_WORST_CASE_USD_PER_EXECUTION) + evals * Decimal(
        settings.AGENT_FIX_WORST_CASE_USD_PER_EVAL
    )


def is_baseline_label(label: str) -> bool:
    """Whether ``label`` names a baseline or variations check run."""
    normalized = label.strip().lower()
    return (
        normalized == VARIATIONS_LABEL
        or normalized == "baseline"
        or normalized.startswith("baseline-")
        or bool(_BASELINE_LABEL.match(label))
    )


def is_graded_label(label: str) -> bool:
    """Whether a winner's grading reads a check run with this label: the base version's
    baseline repeats and a candidate's final check. No other check run is ever graded."""
    return bool(_BASELINE_LABEL.match(label) or _FINALIST_LABEL.match(label))


_MONEY_STEP = Decimal("0.0001")


def worst_case_usd_per_execution() -> Decimal:
    """What a check run reserves of the fix's budget for each execution: its simulation
    worst case. Platform evals are reserved and capped only once a winner is graded."""
    return _worst_case(0)


def is_voice_environment(environment: HostedHarnessJob | None) -> bool:
    """Whether ``environment`` targets a voice agent."""
    if environment is None:
        return False
    contract = (
        version_contract(environment)
        if environment.environment_version_id is not None
        else None
    )
    return agent_type(environment, contract=contract) == AGENT_TYPE_VOICE


def base_usd_per_execution(environment: HostedHarnessJob | None) -> Decimal:
    """Configured simulation worst-case floor per execution for ``environment``."""
    floor = Decimal(str(settings.AGENT_FIX_WORST_CASE_USD_PER_EXECUTION))
    if is_voice_environment(environment):
        voice_floor = Decimal(
            str(settings.AGENT_FIX_VOICE_WORST_CASE_USD_PER_EXECUTION)
        )
        floor = max(floor, voice_floor)
    return floor


def _observed_run_rate(cost: Decimal | None, scenarios: int | None) -> Decimal:
    if not cost or cost <= 0 or not scenarios or scenarios <= 0:
        return Decimal(0)
    return (Decimal(cost) / Decimal(scenarios)).quantize(
        _MONEY_STEP, rounding=ROUND_CEILING
    )


def observed_usd_per_execution(
    source_run: HostedHarnessJob | None,
    fix_run_ids: Sequence[Any] = (),
) -> Decimal:
    """Highest settled simulation cost per scenario across ``source_run`` and completed
    check runs in ``fix_run_ids``."""
    rate = Decimal(0)
    if (
        source_run is not None
        and not source_run.deleted
        and source_run.state == HostedHarnessJob.State.COMPLETED
    ):
        rate = max(
            rate,
            _observed_run_rate(source_run.fix_cost_usd, source_run.scenario_count),
        )
    if fix_run_ids:
        completed = HostedHarnessJob.no_workspace_objects.filter(
            fix_run_id__in=fix_run_ids,
            state=HostedHarnessJob.State.COMPLETED,
            deleted=False,
            fix_cost_usd__gt=0,
            scenario_count__gt=0,
        ).values_list("fix_cost_usd", "scenario_count")
        for cost, scenarios in completed:
            rate = max(rate, _observed_run_rate(cost, scenarios))
    return rate


def effective_usd_per_execution(fix_run: AgentFixRun) -> Decimal:
    """Simulation budget reserve per execution: ``max(floor, observed_rate)`` where the
    floor accounts for voice environments and observed rates read completed check runs in
    the fix lineage plus ``source_run``."""
    floor = base_usd_per_execution(fix_run.environment)
    observed = observed_usd_per_execution(fix_run.source_run, fix_lineage(fix_run))
    return max(floor, observed).quantize(_MONEY_STEP, rounding=ROUND_CEILING)


def _ceil_rate_sql(cost_expr: Any, scenarios_expr: Any) -> Cast:
    """Compute ceil(cost / scenarios, 0.0001) in SQL to match Python quantization."""
    scale: DecimalField = DecimalField(max_digits=16, decimal_places=4)
    return Cast(
        ExpressionWrapper(
            Func(
                ExpressionWrapper(
                    cost_expr
                    * Value(Decimal("10000"), output_field=scale)
                    / Cast(
                        scenarios_expr, DecimalField(max_digits=12, decimal_places=0)
                    ),
                    output_field=DecimalField(max_digits=20, decimal_places=8),
                ),
                function="CEIL",
                output_field=DecimalField(max_digits=16, decimal_places=0),
            )
            / Value(Decimal("10000"), output_field=scale),
            output_field=scale,
        ),
        DecimalField(max_digits=12, decimal_places=4),
    )


def _sql_per_execution(money: DecimalField) -> Greatest:
    """SQL expression matching ``effective_usd_per_execution`` for list/detail reads."""
    text_floor = Decimal(str(settings.AGENT_FIX_WORST_CASE_USD_PER_EXECUTION)).quantize(
        _MONEY_STEP, rounding=ROUND_CEILING
    )
    voice_floor = max(
        text_floor,
        Decimal(str(settings.AGENT_FIX_VOICE_WORST_CASE_USD_PER_EXECUTION)).quantize(
            _MONEY_STEP, rounding=ROUND_CEILING
        ),
    )
    is_voice = Exists(
        _with_agent_type(
            HostedHarnessJob.no_workspace_objects.filter(id=OuterRef("environment_id"))
        )
        .filter(Q(list_agent_type=AGENT_TYPE_VOICE))
        .values("pk")
    )
    floor_expr = Case(
        When(is_voice, then=Value(voice_floor, output_field=money)),
        default=Value(text_floor, output_field=money),
        output_field=money,
    )
    source_rate_expr = Case(
        When(
            Q(
                source_run__deleted=False,
                source_run__state=HostedHarnessJob.State.COMPLETED,
                source_run__fix_cost_usd__gt=0,
                source_run__scenario_count__gt=0,
            ),
            then=_ceil_rate_sql(
                F("source_run__fix_cost_usd"), F("source_run__scenario_count")
            ),
        ),
        default=Value(Decimal(0), output_field=money),
        output_field=money,
    )
    completed_check_rate = (
        HostedHarnessJob.no_workspace_objects.filter(
            Q(fix_run_id=OuterRef("pk"))
            | Q(fix_run_id=OuterRef("retried_from_id"))
            | Q(fix_run_id=OuterRef("attempt_of_id")),
            state=HostedHarnessJob.State.COMPLETED,
            deleted=False,
            fix_cost_usd__gt=0,
            scenario_count__gt=0,
        )
        .annotate(rate=_ceil_rate_sql(F("fix_cost_usd"), F("scenario_count")))
        .order_by("-rate")
        .values("rate")[:1]
    )
    check_rate_expr = Coalesce(
        Subquery(completed_check_rate, output_field=money),
        Value(Decimal(0), output_field=money),
        output_field=money,
    )
    return Greatest(floor_expr, source_rate_expr, check_rate_expr, output_field=money)


# The repeats of the baseline and of the final check an outside attempt is sized for.
OUTSIDE_REPEATS = 3


def inventory_size(source_run: HostedHarnessJob) -> int:
    """How many scenarios a fix from this run may check, as ``inventory`` reads them: the
    run's pinned suite, or its environment's scenarios when the run was not pinned."""
    if source_run.suite_version_id:
        return HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=source_run.suite_version_id
        ).count()
    return HostedHarnessScenario.no_workspace_objects.filter(
        job_id=source_run.environment_id
    ).count()


def outside_attempt_hold_usd(
    source_run: HostedHarnessJob,
    request: FixRequest,
    attempt_of: AgentFixRun | None,
) -> Decimal:
    """The most an outside attempt's check runs and winner grading hold of its budget, so an
    attempt auto-sized with this budget is never refused for its own runs or forced to drop
    platform evals when grading its winner.

    The screen runs each searched target twice at most and each held-back case once,
    ungraded. The final check runs every scenario OUTSIDE_REPEATS times, plus its platform
    evals if it wins, and its must-pass check may re-run every scenario OUTSIDE_REPEATS
    times more, ungraded: a re-run the budget refused would read as broken and refuse a good
    fix. The baseline runs every scenario OUTSIDE_REPEATS times, plus winner evals, except
    for a repeat an earlier attempt on the run finished that the next one reads again
    (_reused_baselines): its simulation is already paid, so this attempt only needs budget
    for its evals unless an earlier winner claimed it and every finished call already holds
    a verdict of every eval. Unlike check-run admission (which reserves simulation cost
    only), outside attempts intentionally keep eval headroom in their auto-sized budget so
    winner grading fits without dropping evals."""
    environment = source_run.environment
    if environment is None:
        raise HostedHarnessError(
            "fix_source_not_a_run", "Epoch starts from a run", status_code=422
        )
    config_ids = runnable_eval_config_ids(environment.run_test_id)
    per_exec = (
        effective_usd_per_execution(attempt_of)
        if attempt_of is not None
        else max(
            base_usd_per_execution(environment),
            observed_usd_per_execution(source_run),
        ).quantize(_MONEY_STEP, rounding=ROUND_CEILING)
    )
    ungraded: Decimal = per_exec
    graded: Decimal = per_exec + len(config_ids) * Decimal(
        settings.AGENT_FIX_WORST_CASE_USD_PER_EVAL
    )
    every = inventory_size(source_run)
    held_back = set(request.held_back_scenario_keys)
    searched = len(set(request.target_scenario_keys) - held_back)
    reused = [] if attempt_of is None else _reused_baselines(attempt_of)
    lacking = runs_lacking_verdicts(reused, config_ids)
    reused_trials = sum(
        len(span)
        for run in reused
        if (span := _covered_repeats(run, _BASELINE_LABEL)) is not None
    )
    to_grade_trials = sum(
        len(span)
        for run in reused
        if (run.graded_at is None or run.id in lacking)
        and (span := _covered_repeats(run, _BASELINE_LABEL)) is not None
    )
    screen = (2 * searched + len(held_back)) * ungraded
    final = every * OUTSIDE_REPEATS * graded
    confirm = every * OUTSIDE_REPEATS * ungraded
    baseline = every * (
        (OUTSIDE_REPEATS - reused_trials) * graded
        + to_grade_trials * (graded - ungraded)
    )
    return screen + final + confirm + baseline


def with_spend(
    runs: QuerySet[AgentFixRun],
    *,
    eval_count: int | None = None,
    model_held_usd: Decimal | None = None,
    per_execution_usd: Decimal | None = None,
) -> QuerySet[AgentFixRun]:
    """Each fix's spend in billed US dollars. ``fix_spent_usd`` is the engine's model calls,
    every check run's sealed usage and what its evals billed. ``committed_usd`` is what the
    fix's limit is held against: an unsettled simulation holds at least its simulation worst
    case per execution, and once a winner exists, its graded runs actively in ``EVALUATING``
    hold the worst case of the queued evals until grading settles. Ungraded runs and
    pre-winner post-call scoring hold no eval reserve; winner grading caps queued evals to
    what remains of the budget.

    A retry reads again the runs the failed fix finished, and grades them: their evals count
    for the retry (``graded_for``), never for the failed fix that paid their simulation.
    A later winner's top-up of a run another fix claimed counts for the fix that queued it
    (``AgentFixEvalTopUp``), never for the run's owner or adopter, so a closed fix's spend
    stays as it ended.

    ``eval_count`` replaces the queued/live count of billed evals in the holds: a winner's
    grading passes 0 to read what is held without them, and prices the evals it queues
    itself."""
    live = Q(check_runs__deleted=False)
    money = DecimalField(max_digits=12, decimal_places=4)
    top_ups = AgentFixEvalTopUp.no_workspace_objects

    def topped_up(runs: QuerySet[AgentFixEvalTopUp, Any], key: str) -> Coalesce:
        """What later winners' top-ups billed on ``runs``, summed by ``key``."""
        return Coalesce(
            Subquery(
                runs.values(key).annotate(total=Sum("eval_cost_usd")).values("total")
            ),
            Value(Decimal(0)),
            output_field=money,
        )

    # A run's evals, less what later winners' top-ups billed on it: they are theirs.
    own_evals = ExpressionWrapper(
        F("check_runs__fix_eval_cost_usd")
        - topped_up(top_ups.filter(run=OuterRef("check_runs__id")), "run"),
        output_field=money,
    )
    actual = ExpressionWrapper(
        Coalesce(F("check_runs__fix_cost_usd"), Value(Decimal(0)))
        + Case(
            When(
                check_runs__graded_for__isnull=True,
                then=own_evals,
            ),
            default=Value(Decimal(0)),
            output_field=money,
        ),
        output_field=money,
    )
    live_evals = Coalesce(
        Subquery(
            runnable_eval_configs(OuterRef("environment__run_test_id"))
            .values("run_test_id")
            .annotate(total=Count("id"))
            .values("total")
        ),
        0,
        output_field=IntegerField(),
    )
    evals: Any = (
        eval_count
        if eval_count is not None
        else Coalesce(
            Cast(KT("engine_notes__grading_eval_count"), IntegerField()),
            live_evals,
            output_field=IntegerField(),
        )
    )
    winner_version = Subquery(
        AgentFixCandidate.no_workspace_objects.filter(
            fix_run=OuterRef("pk"),
            outcome=AgentFixCandidate.Outcome.WINNER,
        ).values("agent_version_id")[:1],
        output_field=UUIDField(),
    )
    sim_per_execution: Any = (
        Value(per_execution_usd, output_field=money)
        if per_execution_usd is not None
        else _sql_per_execution(money)
    )
    eval_per_execution = evals * Decimal(settings.AGENT_FIX_WORST_CASE_USD_PER_EVAL)
    eval_reserve = ExpressionWrapper(
        F("check_runs__scenario_count") * eval_per_execution,
        output_field=money,
    )
    sim_held = Greatest(
        actual,
        ExpressionWrapper(
            F("check_runs__scenario_count") * sim_per_execution,
            output_field=money,
        ),
        output_field=money,
    )
    # A run a retry adopted holds its simulation's bill here; its evals are the retry's.
    settled = Q(check_runs__fix_cost_usd__isnull=False) & (
        Q(check_runs__test_execution__status__in=_SETTLED_RUN_STATUSES)
        | Q(check_runs__graded_for__isnull=False)
    )
    # Evals are held only once a winner exists and its graded runs (baselines and the
    # winner's own final checks) are actively in EVALUATING — never during pre-winner
    # post-call CSAT scoring or on a rejected finalist's runs.
    winner_graded = (
        Q(check_runs__fix_label__regex=_BASELINE_LABEL.pattern)
        & Q(IsNull(winner_version, False))
    ) | (
        Q(check_runs__fix_label__regex=_FINALIST_LABEL.pattern)
        & Q(Exact(F("check_runs__agent_version_id"), winner_version))
    )
    evaluating = (
        winner_graded
        & Q(check_runs__graded_for__isnull=True)
        & Q(check_runs__test_execution__status=TestExecution.ExecutionStatus.EVALUATING)
    )
    grading_held = Greatest(
        actual,
        Case(
            When(
                check_runs__fix_cost_usd__isnull=False,
                then=ExpressionWrapper(
                    F("check_runs__fix_cost_usd") + eval_reserve,
                    output_field=money,
                ),
            ),
            default=ExpressionWrapper(
                F("check_runs__scenario_count")
                * ExpressionWrapper(
                    sim_per_execution + eval_per_execution, output_field=money
                ),
                output_field=money,
            ),
            output_field=money,
        ),
        output_field=money,
    )
    spent = Coalesce(Sum(actual, filter=live), Value(Decimal(0)), output_field=money)
    committed = Coalesce(
        Sum(
            Case(
                When(settled, then=actual),
                When(evaluating, then=grading_held),
                default=sim_held,
                output_field=money,
            ),
            filter=live,
        ),
        Value(Decimal(0)),
        output_field=money,
    )
    # The runs it read again: what their evals billed, and the worst case of the evals its
    # winner's grading runs on them, only once a winner exists and grading is in progress.
    adopted = HostedHarnessJob.no_workspace_objects.filter(
        graded_for=OuterRef("pk"), deleted=False
    ).values("graded_for")
    adopted_billed = ExpressionWrapper(
        Coalesce(
            Subquery(adopted.annotate(total=Sum("fix_eval_cost_usd")).values("total")),
            Value(Decimal(0)),
            output_field=money,
        )
        - topped_up(
            top_ups.filter(run__graded_for=OuterRef("pk"), run__deleted=False),
            "run__graded_for",
        ),
        output_field=money,
    )

    def adopted_executions(runs: QuerySet[HostedHarnessJob, Any]) -> Coalesce:
        return Coalesce(
            Subquery(runs.annotate(total=Sum("scenario_count")).values("total")), 0
        )

    grading = adopted.exclude(test_execution__status__in=_SETTLED_RUN_STATUSES)
    adopted_held = Case(
        When(
            IsNull(winner_version, False),
            then=ExpressionWrapper(
                adopted_executions(grading) * eval_per_execution,
                output_field=money,
            ),
        ),
        default=Value(Decimal(0)),
        output_field=money,
    )
    # The runs another fix claimed that this fix's winner topped up: what their evals
    # billed it, and the worst case of its queued evals while their grading is in progress.
    mine = top_ups.filter(fix_run=OuterRef("pk"), run__deleted=False)
    top_up_billed = topped_up(mine, "fix_run")
    top_up_grading = Coalesce(
        Subquery(
            mine.exclude(run__test_execution__status__in=_SETTLED_RUN_STATUSES)
            .values("fix_run")
            .annotate(total=Sum("run__scenario_count"))
            .values("total")
        ),
        0,
    )
    top_up_held = Case(
        When(
            IsNull(winner_version, False),
            then=ExpressionWrapper(
                top_up_grading * eval_per_execution, output_field=money
            ),
        ),
        default=Value(Decimal(0)),
        output_field=money,
    )
    # In-flight model calls reserve budget once per fix, not once per check run.
    # Locked model admission supplies its freshly pruned total. Other readers
    # conservatively count the cached total until its last receipt expires.
    model_held = (
        Value(model_held_usd, output_field=money)
        if model_held_usd is not None
        else Case(
            When(
                GreaterThan(
                    Cast(KT("engine_notes__model_hold_latest_expiry"), DateTimeField()),
                    Now(),
                ),
                then=Cast(KT("engine_notes__model_held_usd"), money),
            ),
            default=Value(Decimal(0)),
            output_field=money,
        )
    )
    return runs.annotate(
        fix_spent_usd=ExpressionWrapper(
            F("spent_usd") + spent + adopted_billed + top_up_billed,
            output_field=money,
        ),
        committed_usd=ExpressionWrapper(
            F("spent_usd")
            + model_held
            + committed
            + adopted_billed
            + adopted_held
            + top_up_billed
            + top_up_held,
            output_field=money,
        ),
    )


def committed_usd(
    fix_run: AgentFixRun,
    *,
    eval_count: int | None = None,
    model_held_usd: Decimal | None = None,
    per_execution_usd: Decimal | None = None,
) -> Decimal:
    """What the fix's limit is held against: its spend, simulation worst cases for unsettled
    check runs, and active winner-grading eval reserves. ``eval_count`` is ``with_spend``'s."""
    # committed_usd is with_spend's annotation, which the Django plugin cannot see.
    committed: Decimal = (
        with_spend(  # type: ignore[misc]
            AgentFixRun.no_workspace_objects.filter(id=fix_run.id),
            eval_count=eval_count,
            model_held_usd=model_held_usd,
            per_execution_usd=per_execution_usd,
        )
        .values_list("committed_usd", flat=True)
        .get()
    )
    return committed


def run_number(path: str = "") -> Subquery:
    """A run's place among its environment's runs, for the run at ``path`` (e.g.
    ``"source_run__"``); the count ``run_summaries`` shows."""
    return Subquery(
        user_executions()
        .filter(
            run_test=OuterRef(f"{path}test_execution__run_test"),
            created_at__lte=OuterRef(f"{path}test_execution__created_at"),
        )
        .values("run_test")
        .annotate(total=Count("id"))
        .values("total")
    )


def agent_identity(version: AgentVersion) -> AgentIdentity:
    """How the user names an agent version: its agent, kind, number and, for a GitHub
    agent, the branch and commit it was built from."""
    runtime = getattr(version, "harness_runtime", None)
    source = (runtime.source if runtime else None) or {}
    kind = str(runtime.source_kind) if runtime else ""
    ref = None
    if kind == HarnessAgentVersionRuntime.SourceKind.GITHUB:
        branch = short_ref(source.get("ref")) or "default branch"
        commit = str(source.get("commit_sha") or "")[:7]
        ref = f"{branch} @ {commit}" if commit else branch
    return AgentIdentity(
        id=str(version.agent_definition_id),
        name=version.agent_definition.agent_name,
        kind=kind,
        version_id=str(version.id),
        version_number=version.version_number,
        ref=ref,
    )


def with_result_links(runs: QuerySet[HostedHarnessJob]) -> QuerySet[HostedHarnessJob]:
    """Check runs with the ids their results open by, as ``linked_run_test_id`` and
    ``linked_test_execution_id``. A deleted run or execution keeps its row, but its
    page no longer opens: the read names none of it, as for a fix's source run."""
    run_live = Q(run_test__deleted=False)
    return runs.annotate(
        linked_run_test_id=Case(
            When(run_live, then=F("run_test_id")),
            default=None,
            output_field=UUIDField(),
        ),
        linked_test_execution_id=Case(
            When(
                run_live & Q(test_execution__deleted=False),
                then=F("test_execution_id"),
            ),
            default=None,
            output_field=UUIDField(),
        ),
    )


def fix_runs_for_read(runs: QuerySet[AgentFixRun]) -> QuerySet[AgentFixRun]:
    """Fixes with everything their read shows: spend, candidates, check runs, and the
    numbers and names the user knows the fix, its run and its agent by."""
    check_runs = with_result_links(
        HostedHarnessJob.no_workspace_objects.only(
            "id",
            "fix_run_id",
            "fix_label",
            "state",
            "scenario_count",
            "run_test_id",
            "test_execution_id",
            "agent_version_id",
            "created_at",
            "terminal_at",
        ).order_by("created_at")
    )
    number = (
        AgentFixRun.no_workspace_objects.filter(
            environment=OuterRef("environment"), created_at__lte=OuterRef("created_at")
        )
        .values("environment")
        .annotate(total=Count("id"))
        .values("total")
    )
    # A deleted run keeps its row, but its page no longer opens: the fix names no run.
    source_live = Q(
        source_run__deleted=False, source_run__test_execution__deleted=False
    )
    return (
        with_spend(runs)
        .annotate(
            number=Subquery(number),
            source_execution_id=Case(
                When(source_live, then=F("source_run__test_execution_id")),
                default=None,
                output_field=UUIDField(),
            ),
            source_run_number=Case(
                When(source_live, then=run_number("source_run__")),
                default=None,
                output_field=IntegerField(),
            ),
            retry_taken=Exists(
                retries_taking_the_retry(
                    Coalesce(
                        OuterRef("retried_from_id"),
                        OuterRef("pk"),
                        output_field=UUIDField(),
                    )
                )
            ),
            continuation_taken=Exists(retries_taking_the_retry(OuterRef("pk"))),
        )
        .select_related(
            "source_run__environment_version",
            "environment__environment_version",
            "environment__agent_version__agent_definition",
            "environment__agent_version__harness_runtime",
            "base_agent_version__agent_definition",
            "base_agent_version__harness_runtime",
            "closed_by",
        )
        .prefetch_related(
            "candidates__agent_version",
            "candidates__override_by",
            Prefetch("check_runs", queryset=check_runs, to_attr="check_run_list"),
        )
    )


def fix_step(fix_run: AgentFixRun) -> str | None:
    """The user's step the fix is on. A finished fix is done, whatever the engine last said."""
    if fix_run.state not in AgentFixRun.ACTIVE_STATES:
        return FixStep.DONE.value
    return fix_run.step or None


def held_back_cases(fix_run: AgentFixRun) -> int:
    """The different cases of the run the fix held back, a variation counting as the case
    it varies."""
    request = FixRequest.model_validate(fix_run.request)
    return len(
        {
            request.variation_parents.get(key, key)
            for key in request.held_back_scenario_keys
        }
    )


def too_few_held_back(fix_run: AgentFixRun) -> bool:
    """Whether too few cases were held back to call this fix verified, however it scored,
    none included: they must come from HELD_BACK_VERIFIED_MIN different cases of the run.
    Its pull request opens as a draft."""
    return held_back_cases(fix_run) < HELD_BACK_VERIFIED_MIN


def limited_validation(fix_run: AgentFixRun) -> bool:
    """Whether some cases were held back, but too few to call this fix verified. A fix with
    none held back is proven on the targets only instead."""
    return held_back_cases(fix_run) > 0 and too_few_held_back(fix_run)


# The tiers the engine's final check records for a finalist, in order.
VERDICT_TIERS = (
    "static",
    "target",
    "held-back",
    "must-pass",
    "repeats",
    "ceilings",
    "model-lock",
)
# The tiers that read skipped when what they check could not be measured. That proves
# nothing either way, and refuses no candidate.
UNVERIFIED_TIERS = frozenset({"ceilings", "model-lock"})


def verdict_tiers(candidate: AgentFixCandidate) -> list[VerdictTier]:
    """A candidate's checks as the fix page and the pull request read them, parsed from its
    stored verdict: a check stored before a field existed reads that field's default.

    An older engine gave the cost and latency check one status. For an agent whose cost the
    platform does not meter, that status judged the reply time alone and the cost was never
    measured. So the check reads as its reply time with that status, a cost unknown, and
    not verified."""
    tiers = [
        VerdictTier.model_validate(tier)
        for tier in (candidate.verdict or {}).get("tiers") or []
    ]
    if FixRequest.model_validate(candidate.fix_run.request).meters_agent_cost:
        return tiers
    return [
        _unmetered_ceilings(tier)
        if tier.name == "ceilings" and not tier.parts
        else tier
        for tier in tiers
    ]


def _unmetered_ceilings(tier: VerdictTier) -> VerdictTier:
    cost = VerdictTierPart(name="agent cost", status="skipped")
    # A skipped tier may not have measured the reply time either, so it says none.
    if tier.status not in ("passed", "failed"):
        return tier.model_copy(update={"parts": [cost]})
    latency = VerdictTierPart(name="reply latency", status=tier.status)
    return tier.model_copy(
        update={
            "status": "failed" if tier.status == "failed" else "skipped",
            "parts": [latency, cost],
        }
    )


def overridable_regressions(candidate: AgentFixCandidate) -> list[str]:
    """The must-pass checks a refused candidate regressed on, as "scenario key: check",
    when nothing else refused it: its verdict holds the final check's every tier, each one
    passed but must-pass, and no check is on a case the user protected. Such a candidate
    may ship on the user's reason; for any other the list is empty."""
    if candidate.outcome != AgentFixCandidate.Outcome.REJECTED:
        return []
    verdict = candidate.verdict or {}
    # Fail closed: a verdict missing a tier, or naming one twice, proves too little.
    recorded = [
        (tier.get("name"), tier.get("status")) for tier in verdict.get("tiers") or []
    ]
    # An engine before the model-lock tier checked the lock inside the screens' tiers,
    # and every tier it skipped went unrun: its verdicts are read as they always were.
    locked = any(name == "model-lock" for name, _ in recorded)
    tiers = [
        (
            name,
            "passed"
            if locked and name in UNVERIFIED_TIERS and status == "skipped"
            else status,
        )
        for name, status in recorded
    ]
    # The frozen plan, not the verdict being checked, says whether the final check owed a
    # held-back tier: the engine drops that tier when it froze no held-back case.
    held_back = (candidate.fix_run.plan or {}).get("held_back")
    if not isinstance(held_back, int) or isinstance(held_back, bool):
        return []
    expected = [
        (name, "failed" if name == "must-pass" else "passed")
        for name in VERDICT_TIERS
        if (held_back or name != "held-back") and (locked or name != "model-lock")
    ]
    regressions = verdict.get("must_pass_regressions") or []
    # The engine names a lost protected case only in prose, so every regression on a
    # protected case counts as one: a protected case is never shipped regressed.
    protected = candidate.fix_run.request.get("protected_scenario_keys") or []
    if tiers != expected or any(
        check.startswith(f"{key}: ") for check in regressions for key in protected
    ):
        return []
    return list(regressions)


def retries_taking_the_retry(original_id: Any) -> QuerySet[AgentFixRun]:
    """The retries of a failed fix that took its one retry: each that started, or still
    waits to start. One that ended before it started (it could not be scheduled, or waited
    too long for a slot) spent nothing, so the retry stays free."""
    return AgentFixRun.no_workspace_objects.filter(
        Q(started_at__isnull=False) | Q(state__in=AgentFixRun.ACTIVE_STATES),
        retried_from_id=original_id,
    )


def was_the_retry(fix_run: AgentFixRun) -> bool:
    """A retry that started, so it took its failed fix's one retry."""
    return fix_run.retried_from_id is not None and fix_run.started_at is not None


def is_retryable(fix_run: AgentFixRun) -> bool:
    """Whether Retry starts this failed fix again, or the one it retried when it never
    started. Whatever failed it, the user may try once more, and only once: a retry that
    started and fails is not retried again. An outside attempt is never retried: its coding
    agent submits again. A fix that came through fix_runs_for_read answers without a query."""
    if (
        fix_run.state != AgentFixRun.State.FAILED
        or was_the_retry(fix_run)
        or is_outside_attempt(fix_run)
        or is_recheck(fix_run)
        or (fix_run.request or {}).get("continued_from_budget_usd") is not None
    ):
        return False
    taken = getattr(fix_run, "retry_taken", None)
    if taken is None:
        original_id = fix_run.retried_from_id or fix_run.id
        taken = retries_taking_the_retry(original_id).exists()
    return not taken


def is_outside_attempt(fix_run: AgentFixRun) -> bool:
    """Whether the fix verifies a tree a person's own coding agent submitted."""
    return bool((fix_run.request or {}).get("outside_candidate"))


def is_recheck(fix_run: AgentFixRun) -> bool:
    """Whether the fix re-checks an earlier winner's patch on a newer agent version."""
    return bool((fix_run.request or {}).get("recheck"))


def is_continuable(fix_run: AgentFixRun) -> bool:
    """Whether this paused Epoch can resume in place with added credits or time."""
    if (
        fix_run.state not in AgentFixRun.PAUSE_STATES
        or bool(fix_run.closed_as)
        or fix_run.source_run_id is None
        or is_outside_attempt(fix_run)
        or is_recheck(fix_run)
        or bool((fix_run.request or {}).get("verify_change"))
    ):
        return False
    if fix_run.state == AgentFixRun.State.OUT_OF_BUDGET:
        own_spent = getattr(fix_run, "fix_spent_usd", None)
        spent_floor = (
            Decimal(own_spent)
            if own_spent is not None
            else Decimal(fix_run.spent_usd or 0)
        )
        if max(lineage_budget_usd(fix_run), spent_floor) >= Decimal(BUDGET_CREDITS_MAX):
            return False
    taken = getattr(fix_run, "continuation_taken", None)
    if taken is None:
        taken = retries_taking_the_retry(fix_run.id).exists()
    return not taken


def lineage_spent_usd(fix_run: AgentFixRun) -> Decimal:
    """Total billed spend (model calls + check runs + evals) across this Epoch and any
    earlier runs it continued/retried. Never falls back to unannotated ``spent_usd``."""
    if fix_run.retried_from_id is None and fix_run.attempt_of_id is None:
        own = getattr(fix_run, "fix_spent_usd", None)
        if own is not None:
            return Decimal(own)
        row = with_spend(
            AgentFixRun.no_workspace_objects.filter(id=fix_run.id).only(
                "id", "spent_usd"
            )
        ).first()
        return Decimal(getattr(row, "fix_spent_usd", None) or 0) if row else Decimal(0)
    ids = fix_lineage(fix_run)
    rows = with_spend(
        AgentFixRun.no_workspace_objects.filter(id__in=ids).only("id", "spent_usd")
    )
    return sum(
        (Decimal(getattr(row, "fix_spent_usd", None) or 0) for row in rows),
        Decimal(0),
    )


def lineage_budget_usd(fix_run: AgentFixRun) -> Decimal:
    """Total budget authorized for this Epoch's lineage (or its own budget if not continued)."""
    req = fix_run.request or {}
    raw = req.get("lineage_budget_usd") or req.get("budget_usd") or 0
    return Decimal(str(raw))


def estimated_seconds_remaining(fix_run: AgentFixRun) -> int | None:
    """Honest time-left estimate while running: None until >=1 check run completes, then
    median completed check-run duration * remaining steps, clamped to the run's deadline."""
    if fix_run.state not in AgentFixRun.ACTIVE_STATES:
        return None
    check_runs: list[HostedHarnessJob] = list(
        getattr(fix_run, "check_run_list", None) or ()
    )
    now = timezone.now()
    durations = [
        max(1.0, (run.terminal_at - run.created_at).total_seconds())
        for run in check_runs
        if run.state == HostedHarnessJob.State.COMPLETED
        and run.terminal_at is not None
        and run.created_at is not None
    ]
    if not durations:
        return None
    med = float(median(durations))
    req = fix_run.request or {}
    if is_recheck(fix_run):
        spec = req.get("recheck") or {}
        total_steps = 1 if spec.get("reused_baseline_run_id") else 2
        remaining_steps = max(0, total_steps - len(durations))
    elif req.get("verify_change"):
        remaining_steps = max(0, 1 - len(durations))
    else:
        plan = fix_run.plan or {}
        max_candidates = int(plan.get("max_candidates") or 4)
        repeats = int(plan.get("repeats") or 2)
        completed_runs = [
            r
            for r in check_runs
            if r.state == HostedHarnessJob.State.COMPLETED
            and r.terminal_at is not None
            and r.created_at is not None
        ]
        completed_baselines = sum(
            len(span)
            for r in check_runs
            if r.state == HostedHarnessJob.State.COMPLETED
            and (span := _covered_repeats(r, _BASELINE_LABEL)) is not None
        )
        completed_finalists = sum(
            len(span)
            for r in check_runs
            if r.state == HostedHarnessJob.State.COMPLETED
            and (span := _covered_repeats(r, _FINALIST_LABEL)) is not None
        )
        completed_screens = sum(
            1
            for r in completed_runs
            if not _BASELINE_LABEL.match(r.fix_label or "")
            and not _FINALIST_LABEL.match(r.fix_label or "")
        )
        step = fix_run.step or ""
        if step == FixStep.VERIFY.value:
            remaining_steps = max(1, repeats - completed_finalists)
        elif step == FixStep.SEARCH.value:
            remaining_steps = max(0, max_candidates - completed_screens) + repeats
        elif step == FixStep.REPRODUCE.value:
            remaining_steps = (
                max(0, repeats - completed_baselines) + max_candidates + repeats
            )
        else:
            remaining_steps = max(
                1,
                repeats
                + max_candidates
                + repeats
                - (completed_baselines + completed_screens + completed_finalists),
            )
    active_credit = 0.0
    for run in check_runs:
        if run.state not in FINISHED_RUN_STATES and run.created_at is not None:
            elapsed = max(0.0, (now - run.created_at).total_seconds())
            active_credit += min(med * 0.9, elapsed)
    raw_seconds = max(0.0, remaining_steps * med - active_credit)
    until_deadline = max(0, int((fix_deadline(fix_run) - now).total_seconds()))
    return min(int(round(raw_seconds)), until_deadline)


def agent_moved_on(
    fix_run: AgentFixRun, *, candidates: Sequence[AgentFixCandidate] | None = None
) -> bool:
    """Whether the environment's default DB AgentVersion moved past this Epoch's base
    version (excluding when this Epoch's own winner became the current default).

    List and detail reads check DB ``environment.agent_version_id`` (zero extra queries);
    git-side drift without a newly synced AgentVersion is still caught at PR open."""
    environment = fix_run.environment
    if environment is None or environment.agent_version_id is None:
        return False
    current_id = environment.agent_version_id
    if current_id == fix_run.base_agent_version_id:
        return False
    items = (
        list(candidates) if candidates is not None else list(fix_run.candidates.all())
    )
    if any(
        c.outcome == AgentFixCandidate.Outcome.WINNER
        and c.agent_version_id == current_id
        for c in items
    ):
        return False
    return True


def current_agent_version_view(fix_run: AgentFixRun) -> dict[str, Any] | None:
    """Preloaded current default agent version of ``fix_run.environment`` (0 N+1)."""
    environment = fix_run.environment
    if environment is None or environment.agent_version_id is None:
        return None
    version = environment.agent_version
    if version is None:
        return None
    label = version.version_name or (
        f"v{version.version_number}" if version.version_number is not None else None
    )
    ref = None
    try:
        runtime = version.harness_runtime
    except HarnessAgentVersionRuntime.DoesNotExist:
        runtime = None
    if (
        runtime is not None
        and runtime.source_kind == HarnessAgentVersionRuntime.SourceKind.GITHUB
    ):
        source = runtime.source if isinstance(runtime.source, Mapping) else {}
        branch = short_ref(source.get("ref")) or "default branch"
        commit = str(source.get("commit_sha") or "")[:7]
        ref = f"{branch} @ {commit}" if commit else branch
    return {
        "id": version.id,
        "version_number": version.version_number,
        "label": label,
        "ref": ref,
    }


def recheck_required_keys(fix_run: AgentFixRun) -> list[str]:
    """Ordered unique scenario keys required to re-check ``fix_run``'s winning change."""
    req = fix_run.request or {}
    return list(
        dict.fromkeys(
            [
                *(req.get("held_back_scenario_keys") or []),
                *(req.get("target_scenario_keys") or []),
                *(req.get("protected_scenario_keys") or []),
            ]
        )
    )


def reusable_recheck_baseline(
    fix_run: AgentFixRun,
    current_version_id: UUID,
    required_keys: Sequence[str],
) -> HostedHarnessJob | None:
    """Find a completed user run on ``current_version_id`` whose environment version,
    suite version, and judged scenarios cover every scenario required for re-check."""
    if not required_keys:
        return None
    expected_env_ver = fix_run.environment.environment_version_id or (
        fix_run.source_run.environment_version_id
        if fix_run.source_run_id and fix_run.source_run is not None
        else None
    )
    expected_suite_ver = fix_run.suite_version_id or (
        fix_run.source_run.suite_version_id
        if fix_run.source_run_id and fix_run.source_run is not None
        else fix_run.environment.suite_version_id
    )
    filters: dict[str, Any] = {
        "environment_id": fix_run.environment_id,
        "agent_version_id": current_version_id,
        "state": HostedHarnessJob.State.COMPLETED,
        "deleted": False,
        "test_execution__isnull": False,
        "test_execution__deleted": False,
    }
    if expected_env_ver is not None:
        filters["environment_version_id"] = expected_env_ver
    if expected_suite_ver is not None:
        filters["suite_version_id"] = expected_suite_ver
    wanted = set(required_keys)
    candidates = (
        HostedHarnessJob.no_workspace_objects.filter(user_runs(), **filters)
        .annotate(number=run_number())
        .order_by("-terminal_at", "-created_at")[:5]
    )
    for run in candidates:
        judged = {row.key for row in scenario_results(run) if row.passed is not None}
        if wanted.issubset(judged):
            return run
    return None


def recheck_preview(fix_run: AgentFixRun) -> dict[str, Any] | None:
    """Cost and baseline-reuse preview for re-checking a stale unshipped winner on the
    environment's current agent version. Computed on detail reads only."""
    if (
        fix_run.state in AgentFixRun.ACTIVE_STATES
        or (is_outside_attempt(fix_run) and fix_run.state != AgentFixRun.State.READY)
        or fix_run.closed_as
        or bool((fix_run.request or {}).get("variation_parents"))
        or not agent_moved_on(fix_run)
    ):
        return None
    winner = fix_winner(fix_run)
    if winner is None or not winner.patch_object_key or winner.pull_request_url:
        return None
    current_version = current_agent_version_view(fix_run)
    if current_version is None:
        return None
    keys = recheck_required_keys(fix_run)
    if not keys:
        return None
    baseline = reusable_recheck_baseline(fix_run, current_version["id"], keys)
    steps = 1 if baseline is not None else 2
    per_exec = effective_usd_per_execution(fix_run)
    estimated_credits = round(
        float(len(keys) * steps * per_exec), shown_credit_places()
    )
    return {
        "reuses_baseline": baseline is not None,
        "baseline_run_id": baseline.test_execution_id if baseline is not None else None,
        "baseline_run_number": (
            getattr(baseline, "number", None) if baseline is not None else None
        ),
        "steps": steps,
        "scenario_count": len(keys),
        "estimated_credits": estimated_credits,
        "target_agent_version": current_version,
    }


def fix_lineage(fix_run: AgentFixRun) -> list[Any]:
    """The fix's id, then the ids of the fixes whose check runs it reuses, newest first:
    the failed fixes it retries, or the outside attempts on its run before it."""
    ids, seen = [fix_run.id], {fix_run.id}
    earlier = fix_run.retried_from_id or fix_run.attempt_of_id
    while earlier is not None and earlier not in seen:
        seen.add(earlier)
        ids.append(earlier)
        before = (
            AgentFixRun.no_workspace_objects.filter(id=earlier)
            .values_list("retried_from_id", "attempt_of_id")
            .first()
        )
        earlier = (before[0] or before[1]) if before else None
    return ids


def fix_lineages(fix_runs: Iterable[AgentFixRun]) -> dict[Any, list[Any]]:
    """Batched fix_lineage for many runs: one query per hop across the whole page."""
    runs = list(fix_runs)
    if not runs:
        return {}
    parent_by_id: dict[Any, Any] = {
        run.id: run.retried_from_id or run.attempt_of_id for run in runs
    }
    frontier = {parent for parent in parent_by_id.values() if parent is not None}
    while frontier:
        to_fetch = frontier - parent_by_id.keys()
        if not to_fetch:
            break
        next_frontier: set[Any] = set()
        for (
            run_id,
            retried_from_id,
            attempt_of_id,
        ) in AgentFixRun.no_workspace_objects.filter(id__in=to_fetch).values_list(
            "id", "retried_from_id", "attempt_of_id"
        ):
            parent = retried_from_id or attempt_of_id
            parent_by_id[run_id] = parent
            if parent is not None and parent not in parent_by_id:
                next_frontier.add(parent)
        for missing in to_fetch - parent_by_id.keys():
            parent_by_id[missing] = None
        frontier = next_frontier

    result: dict[Any, list[Any]] = {}
    for run in runs:
        ids, seen = [run.id], {run.id}
        earlier = parent_by_id.get(run.id)
        while earlier is not None and earlier not in seen:
            seen.add(earlier)
            ids.append(earlier)
            earlier = parent_by_id.get(earlier)
        result[run.id] = ids
    return result


# Mirrors the engine's infrastructure floor (`failed > total * 0.25`): a completed check
# run with more than a quarter of its trials errored, unjudged, or missing a receipt is
# not usable evidence and must run again on retry instead of being read again.
_MAX_REUSE_ERROR_DENOMINATOR = 4


def reusable_check_run_ids(run_ids: Collection[Any]) -> set[Any]:
    """Ids of completed check runs with enough valid judged trials to reuse on retry: at
    least one scheduled trial and at most 25% errored, unjudged, or missing a receipt."""
    ids = list(run_ids)
    if not ids:
        return set()
    counts: dict[Any, list[int]] = {}
    for (
        job_id,
        scenario_key,
        raw_receipt,
        unverified,
        withheld,
        raw_excused,
        raw_failing,
        raw_variation_parents,
    ) in (
        HostedHarnessExecution.no_workspace_objects.filter(job_id__in=ids)
        .annotate(
            _receipt=KeyTransform(
                "hosted_harness_receipt", F("call_execution__call_metadata")
            ),
            _unverified=KeyTransform(
                UNVERIFIED_KEY, F("call_execution__call_metadata")
            ),
            _withheld=Case(
                When(
                    **{
                        f"call_execution__call_metadata__{HARNESS_VERDICT_WITHHELD_KEY}": True
                    },
                    then=Value(True),
                ),
                default=Value(False),
                output_field=BooleanField(),
            ),
            _excused=KeyTransform("excused_sub_goals", F("job__fix_run__request")),
            _failing=KeyTransform("failing_sub_goals", F("job__fix_run__request")),
            _variation_parents=KeyTransform(
                "variation_parents", F("job__fix_run__request")
            ),
        )
        .values_list(
            "job_id",
            "source_scenario__scenario_key",
            "_receipt",
            "_unverified",
            "_withheld",
            "_excused",
            "_failing",
            "_variation_parents",
        )
    ):
        pair = counts.setdefault(job_id, [0, 0])
        pair[0] += 1
        frozen_excused = raw_excused if isinstance(raw_excused, Mapping) else None
        variation_parents = (
            raw_variation_parents
            if isinstance(raw_variation_parents, Mapping)
            else None
        )
        required_sub_goals = (
            [str(one) for one in raw_failing if one]
            if isinstance(raw_failing, list)
            else ()
        )
        allowed = (
            _excused_for_key(frozen_excused, scenario_key, variation_parents)
            if scenario_key
            else None
        )
        receipt = _effective_receipt(
            {
                "hosted_harness_receipt": raw_receipt,
                UNVERIFIED_KEY: unverified,
                HARNESS_VERDICT_WITHHELD_KEY: bool(withheld),
            },
            allowed or (),
        )
        if not isinstance(receipt, Mapping) or _record_error(
            receipt,
            judged_sub_goals(receipt),
            allowed_excused=allowed,
            required_sub_goals=required_sub_goals,
        ):
            pair[1] += 1
    return {
        job_id
        for job_id, (total, errored) in counts.items()
        if total > 0 and errored * _MAX_REUSE_ERROR_DENOMINATOR <= total
    }


def check_run_reusable(run: HostedHarnessJob) -> bool:
    """Whether a completed check run has enough valid judged trials to reuse on retry."""
    return run.id in reusable_check_run_ids((run.id,))


def _baseline_matches_active_runtime(baseline: HostedHarnessJob) -> bool:
    """Whether an earlier fix's completed baseline ran on the active sandbox snapshot
    digest and parallelism admission guard. Returns False after a snapshot upgrade,
    missing recorded digest on a pinned runtime, or admission unlock so retries and
    next attempts do not stay pinned to 1."""
    payload = baseline.payload if isinstance(baseline.payload, Mapping) else {}
    configured = settings.AGENT_FIX_CHECK_RUN_PARALLELISM
    raw_runtime = payload.get("runtime")
    runtime = dict(raw_runtime) if isinstance(raw_runtime, Mapping) else {}
    probe = {
        **payload,
        "runtime": {**runtime, "parallelism": configured},
    }
    try:
        active = launch_snapshot_digest(probe).strip()
    except ValueError:
        active = sandbox_runtime_policy().digest.strip()
    attempt = baseline.attempts.order_by("-attempt_number").first()
    recorded = ((attempt.snapshot_digest if attempt is not None else "") or "").strip()
    if recorded != active:
        return False
    metadata = payload.get("metadata")
    clamped = (
        metadata.get("parallelism_clamped") if isinstance(metadata, Mapping) else None
    )
    if isinstance(clamped, Mapping):
        raw_admitted = clamped.get("admitted")
        if raw_admitted and not isinstance(raw_admitted, bool):
            try:
                previous_admitted = int(raw_admitted)
                current_admitted = admitted_slots(probe, active)
            except (TypeError, ValueError):
                return False
            if previous_admitted > 0 and current_admitted > previous_admitted:
                return False
    return True


def _latched_parallelism(fix_run: AgentFixRun) -> int | None:
    """The parallelism pinned on ``fix_run`` when it reused an earlier fix's baseline."""
    notes = fix_run.engine_notes
    raw = notes.get("check_run_parallelism") if isinstance(notes, Mapping) else None
    if raw is None:
        fresh = (
            AgentFixRun.no_workspace_objects.filter(id=fix_run.id)
            .values_list("engine_notes", flat=True)
            .first()
        )
        raw = fresh.get("check_run_parallelism") if isinstance(fresh, Mapping) else None
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
        return raw
    return None


def check_run_parallelism(
    fix_run: AgentFixRun, *, for_next_attempt: bool = False
) -> int:
    """The parallelism a fix's next check run asks for. Arms compare only at one
    parallelism, and a baseline can run below the setting: a bundle sealed by an older
    runtime can hold its agent to one world while a new candidate's would not. So
    candidates follow the baseline.

    The pre-engine variations run is excluded because candidates never compare against it.
    A baseline from ``fix_run`` itself, or a parallelism latched when ``fix_run`` reused
    an earlier fix's baseline, anchors ``fix_run``'s remaining runs so an in-flight engine
    never sees mismatched arms after a mid-run deploy. An unlatched baseline from an
    earlier fix in the lineage anchors only when its sandbox snapshot digest and admission
    guard still match the active runtime, so a runtime upgrade unlocks parallelism."""
    lineage = fix_lineage(fix_run)
    baselines_qs = HostedHarnessJob.no_workspace_objects.filter(
        fix_run_id__in=lineage,
        agent_version_id=fix_run.base_agent_version_id,
        state=HostedHarnessJob.State.COMPLETED,
        deleted=False,
    ).exclude(fix_label=VARIATIONS_LABEL)
    if for_next_attempt:
        baselines = list(baselines_qs.order_by("-created_at"))
    else:
        baselines = list(
            baselines_qs.order_by(
                Case(
                    When(fix_run_id=fix_run.id, then=Value(0)),
                    default=Value(1),
                    output_field=IntegerField(),
                ),
                "-created_at",
            )
        )
    usable = reusable_check_run_ids([run.id for run in baselines])
    if not for_next_attempt:
        for baseline in baselines:
            if baseline.fix_run_id == fix_run.id and baseline.id in usable:
                return ran_at(baseline)
        if len(lineage) > 1 and (latched := _latched_parallelism(fix_run)) is not None:
            return latched
    for baseline in baselines:
        if baseline.id not in usable:
            continue
        if not _baseline_matches_active_runtime(baseline):
            return settings.AGENT_FIX_CHECK_RUN_PARALLELISM
        return ran_at(baseline)
    return settings.AGENT_FIX_CHECK_RUN_PARALLELISM


def answers_request(
    run: HostedHarnessJob,
    *,
    scenario_keys: Sequence[str],
    trials: int | None,
    parallelism: int | None,
    usable: bool | None = None,
) -> bool:
    """Whether a finished check run answers a request for these scenarios (in any order),
    trials, and parallelism with usable trial results, so a fix reads it again instead of
    running it. An attempt may ask for the same scenarios in another order, and the hold
    counts that run as read again (_reused_baselines). A run at another parallelism is not
    comparable (ran_at), and one whose trials mostly errored is not reusable, so both run
    again; ``parallelism=None`` skips the parallelism check for non-comparative runs such
    as variations."""
    metadata = (run.payload or {}).get("metadata") or {}
    if not (
        sorted(requested_scenario_keys(metadata)) == sorted(scenario_keys)
        and metadata.get("trials") == trials
        and (parallelism is None or ran_at(run) == parallelism)
    ):
        return False
    return check_run_reusable(run) if usable is None else usable


def _expected_packed_baseline_trials() -> dict[int, int]:
    """Start repeat -> trials that `all`-mode packing requests for OUTSIDE_REPEATS."""
    if OUTSIDE_REPEATS >= 3:
        return {1: OUTSIDE_REPEATS - 1, OUTSIDE_REPEATS: 1}
    return {1: OUTSIDE_REPEATS}


def _reused_baselines(attempt_of: AgentFixRun) -> list[HostedHarnessJob]:
    """The baseline repeats the next outside attempt after ``attempt_of`` reads again.
    Mirrors _finished_earlier's exact criteria (label shape, scenarios, trials,
    parallelism, and usability) for the active pack mode so the hold never under-reserves."""
    finished = list(
        HostedHarnessJob.no_workspace_objects.filter(
            fix_run_id__in=fix_lineage(attempt_of),
            fix_label__regex=_BASELINE_LABEL.pattern,
            state=HostedHarnessJob.State.COMPLETED,
            deleted=False,
        ).order_by("created_at")
    )
    if not finished:
        return []
    newest = (finished[-1].payload or {}).get("metadata") or {}
    newest_keys = requested_scenario_keys(newest)
    parallelism = check_run_parallelism(attempt_of, for_next_attempt=True)
    usable = reusable_check_run_ids([run.id for run in finished])
    if settings.AGENT_FIX_PACK_REPEATS.strip().lower() == "all":
        expected = _expected_packed_baseline_trials()
        matching = [
            run
            for run in finished
            if (span := _covered_repeats(run, _BASELINE_LABEL)) is not None
            and expected.get(span.start) == len(span)
            and answers_request(
                run,
                scenario_keys=newest_keys,
                trials=len(span),
                parallelism=parallelism,
                usable=run.id in usable,
            )
        ]
        return _each_repeat(reversed(matching), _BASELINE_LABEL, first_wins=True)
    unpacked = [
        run
        for run in finished
        if (m := _BASELINE_LABEL.match(run.fix_label or "")) is not None
        and m.group(2) is None
    ]
    if not unpacked:
        return []
    newest_unpacked_trials = ((unpacked[-1].payload or {}).get("metadata") or {}).get(
        "trials"
    )
    matching = [
        run
        for run in unpacked
        if answers_request(
            run,
            scenario_keys=newest_keys,
            trials=newest_unpacked_trials,
            parallelism=parallelism,
            usable=run.id in usable,
        )
    ]
    return _each_repeat(matching, _BASELINE_LABEL)[:OUTSIDE_REPEATS]


def base_check_runs(fix_run: AgentFixRun) -> list[HostedHarnessJob]:
    """The base version's check runs a fix's read shows. A retry reuses what the failed fix
    finished, and those runs stay on the failed fix, so they are added here."""
    base = fix_run.base_agent_version_id
    # Set by the read's Prefetch(to_attr=...), which the model type does not declare.
    prefetched = cast(list[HostedHarnessJob], cast(Any, fix_run).check_run_list)
    runs = [run for run in prefetched if run.agent_version_id == base]
    earlier = fix_lineage(fix_run)[1:]
    if not earlier:
        return runs
    labels = {run.fix_label for run in runs}
    candidates = [
        run
        for run in with_result_links(
            HostedHarnessJob.no_workspace_objects.filter(
                fix_run_id__in=earlier,
                agent_version_id=base,
                state=HostedHarnessJob.State.COMPLETED,
                deleted=False,
            )
        ).order_by("-created_at")
        if run.fix_label not in labels
    ]
    usable = reusable_check_run_ids([run.id for run in candidates])
    for run in candidates:
        if run.id in usable and run.fix_label not in labels:
            labels.add(run.fix_label)
            runs.append(run)
    return runs


def _eval_trials(
    run_ids: Iterable[Any], evals: LiveEvals
) -> dict[str, dict[str | None, dict[str, list[int]]]]:
    """Each eval's trials on the given runs, grouped by evaluator revision and scenario:
    [passed, judged]. An eval that errored says nothing about the agent, so it is not a
    trial. Grouping by revision keeps comparisons within a single evaluator revision."""
    trials: dict[str, dict[str | None, dict[str, list[int]]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(lambda: [0, 0]))
    )
    for scenario_key, outputs in HostedHarnessExecution.no_workspace_objects.filter(
        job_id__in=run_ids
    ).values_list("source_scenario__scenario_key", "call_execution__eval_outputs"):
        for config_id, live in evals.items():
            row = (outputs or {}).get(config_id)
            outcome = judge_stored_eval(row, live.spec).outcome
            if outcome in ("passed", "failed"):
                rev = stored_eval_revision(row)
                trials[config_id][rev][scenario_key][0] += outcome == "passed"
                trials[config_id][rev][scenario_key][1] += 1
    return trials


def _pooled(
    trials: Mapping[str, list[int]], scenario_keys: Iterable[str]
) -> tuple[int, int]:
    rows = [trials[key] for key in scenario_keys]
    return sum(one[0] for one in rows), sum(one[1] for one in rows)


# The base version's repeats and a candidate's final check, the runs a winner's evals compare.
# A repeat that failed on our side is asked for once more as ``<label>-again``.
_BASELINE_LABEL = re.compile(r"^baseline-r(\d+)(?:x(\d+))?(?:-again)?$")
_FINALIST_LABEL = re.compile(r"^c\d+-finalist-r(\d+)(?:x(\d+))?(?:-again)?$")


_UNGRADED_STATES = (
    HostedHarnessJob.State.FAILED,
    HostedHarnessJob.State.CANCELED,
    HostedHarnessJob.State.CLEANING_UP,
)


def _covered_repeats(run: HostedHarnessJob, label: re.Pattern[str]) -> range | None:
    """Logical repeat range covered by ``run`` (e.g. baseline-r1x2 covers 1..2; unpacked covers 1)."""
    found = label.match(run.fix_label or "")
    if found is None:
        return None
    start = int(found.group(1))
    packed = int(found.group(2)) if found.group(2) is not None else 1
    return range(start, start + max(1, packed))


def _repeat_start(run: HostedHarnessJob, label: re.Pattern[str]) -> int:
    span = _covered_repeats(run, label)
    return span.start if span is not None else 0


def _each_repeat(
    runs: Iterable[HostedHarnessJob],
    label: re.Pattern[str],
    *,
    first_wins: bool = False,
) -> list[HostedHarnessJob]:
    """Each repeat's run: its replacement when the first failed and the engine asked for it
    again, else the first. Packed runs (e.g. baseline-r1x2) claim their full logical repeat
    span without overlapping unpacked runs. When ``first_wins`` is true, the first valid run
    seen for a repeat span wins (for newest-first streams)."""
    if first_wins:
        selected: list[HostedHarnessJob] = []
        covered: set[int] = set()
        for run in runs:
            if run.state in _UNGRADED_STATES:
                continue
            span = _covered_repeats(run, label)
            if span is None or any(r in covered for r in span):
                continue
            covered.update(span)
            selected.append(run)
        return sorted(selected, key=lambda run: _repeat_start(run, label))
    chosen: dict[range, HostedHarnessJob] = {}
    for run in runs:
        if run.state in _UNGRADED_STATES:
            continue
        span = _covered_repeats(run, label)
        if span is None:
            continue
        if span not in chosen or (run.fix_label or "").endswith("-again"):
            chosen[span] = run
    selected = []
    covered = set()
    for span, run in sorted(
        chosen.items(), key=lambda item: (item[0].start, -len(item[0]))
    ):
        if any(r in covered for r in span):
            continue
        covered.update(span)
        selected.append(run)
    return selected


def fix_winner(fix_run: AgentFixRun) -> AgentFixCandidate | None:
    return next(
        (
            one
            for one in fix_run.candidates.all()
            if one.outcome == AgentFixCandidate.Outcome.WINNER
        ),
        None,
    )


def _candidate_order_key(
    candidate: AgentFixCandidate,
) -> tuple[int, tuple[int, datetime], str]:
    attempt = int(getattr(candidate, "_chain_attempt", candidate.attempt))
    created_at = getattr(candidate, "created_at", None)
    if created_at is None:
        created_key = (1, datetime.max.replace(tzinfo=UTC))
    else:
        dt = (
            timezone.make_aware(created_at, UTC)
            if timezone.is_naive(created_at)
            else created_at
        )
        created_key = (0, dt)
    return (attempt, created_key, str(candidate.id))


def candidate_display_numbers(
    candidates: Iterable[AgentFixCandidate],
) -> dict[UUID, int]:
    """Map each candidate id to its sequential 1-based display number."""
    ordered = sorted(candidates, key=_candidate_order_key)
    return {candidate.id: index for index, candidate in enumerate(ordered, start=1)}


def candidate_siblings(candidate: AgentFixCandidate) -> list[AgentFixCandidate]:
    """Candidates on ``candidate``'s fix run, reusing prefetched cache when present."""
    fix_run_id = getattr(candidate, "fix_run_id", None)
    if fix_run_id is None:
        return [candidate]
    if AgentFixCandidate.fix_run.is_cached(candidate):
        fix_run = candidate.fix_run
        cache = getattr(fix_run, "_prefetched_objects_cache", None) if fix_run else None
        if cache and "candidates" in cache:
            return list(cache["candidates"])
    return list(
        AgentFixCandidate.no_workspace_objects.filter(fix_run_id=fix_run_id).only(
            "id", "attempt", "created_at"
        )
    )


def candidate_display_number(
    candidate: AgentFixCandidate,
    candidates: Iterable[AgentFixCandidate] | None = None,
) -> int:
    """Sequential 1-based display number for ``candidate`` within its fix run."""
    if candidates is not None:
        numbers = candidate_display_numbers(candidates)
        if candidate.id in numbers:
            return numbers[candidate.id]
    chain_attempt = getattr(candidate, "_chain_attempt", None)
    if chain_attempt is not None:
        return max(1, int(chain_attempt))
    if getattr(candidate, "fix_run_id", None) is not None:
        numbers = candidate_display_numbers(candidate_siblings(candidate))
        if candidate.id in numbers:
            return numbers[candidate.id]
    return max(1, int(candidate.attempt or 1))


def graded_check_runs(
    fix_run: AgentFixRun, winner: AgentFixCandidate
) -> tuple[list[HostedHarnessJob], list[HostedHarnessJob]]:
    """The base version's baseline repeats and the winner's final check: the runs a fix's
    evals grade once it has a winner, and all they compare. A retry's baselines include the
    ones it read again from the failed fix, and only those: what its limit holds. A later
    outside attempt's include the baselines an earlier attempt's winner claimed, which keep
    that claim (start_check_run): they are read, and topped up only where a finished call
    lacks a verdict (runs_lacking_verdicts)."""
    check_runs: list[HostedHarnessJob] | None = getattr(fix_run, "check_run_list", None)
    if check_runs is None:
        check_runs = list(
            with_result_links(
                HostedHarnessJob.no_workspace_objects.filter(fix_run=fix_run)
            )
        )
        cast(Any, fix_run).check_run_list = check_runs
    own = [
        run
        for run in check_runs
        if run.agent_version_id == fix_run.base_agent_version_id
    ]
    adopted = list(
        HostedHarnessJob.no_workspace_objects.filter(
            graded_for=fix_run, deleted=False
        ).order_by("created_at")
    )
    labels = {run.fix_label for run in [*own, *adopted]}
    # Newest first, as _finished_earlier reads again: each repeat's newest
    # claimed run is the one this fix compared.
    graded_earlier = [
        run
        for run in HostedHarnessJob.no_workspace_objects.filter(
            fix_run_id__in=fix_lineage(fix_run)[1:],
            agent_version_id=fix_run.base_agent_version_id,
            state=HostedHarnessJob.State.COMPLETED,
            graded_at__isnull=False,
            deleted=False,
        )
        .exclude(fix_label__in=labels)
        .order_by("-created_at")
        if _BASELINE_LABEL.match(run.fix_label)
    ]
    local_base = _each_repeat([*own, *adopted], _BASELINE_LABEL)
    covered: set[int] = set()
    for run in local_base:
        span = _covered_repeats(run, _BASELINE_LABEL)
        if span is not None:
            covered.update(span)
    earlier_base: list[HostedHarnessJob] = []
    for run in _each_repeat(graded_earlier, _BASELINE_LABEL, first_wins=True):
        span = _covered_repeats(run, _BASELINE_LABEL)
        if span is None or any(r in covered for r in span):
            continue
        covered.update(span)
        earlier_base.append(run)
    base = sorted(
        [*local_base, *earlier_base],
        key=lambda run: _repeat_start(run, _BASELINE_LABEL),
    )
    final = _each_repeat(
        (run for run in check_runs if run.agent_version_id == winner.agent_version_id),
        _FINALIST_LABEL,
    )
    return base, final


def _graded_calls(runs: Iterable[HostedHarnessJob]) -> list[tuple[Any, dict[str, Any]]]:
    """Each finished call of ``runs``, as its run's id and its stored eval outputs: the
    calls a winner's grading queues (queue_evals_for_finished_calls) and its read reads."""
    return [
        (job_id, outputs if isinstance(outputs, dict) else {})
        for job_id, outputs in HostedHarnessExecution.no_workspace_objects.filter(
            job_id__in=[run.id for run in runs],
            call_execution__status=CallExecution.CallStatus.COMPLETED,
        ).values_list("job_id", "call_execution__eval_outputs")
    ]


def _lacking(
    calls: Iterable[tuple[Any, dict[str, Any]]],
    config_ids: Collection[str],
    *,
    revisions: Mapping[str, str] | None = None,
) -> set[Any]:
    return {
        job_id
        for job_id, outputs in calls
        if not all(
            is_current_verdict(
                outputs.get(one),
                revisions.get(one) if revisions is not None else None,
            )
            for one in config_ids
        )
    }


def runs_lacking_verdicts(
    runs: Iterable[HostedHarnessJob],
    config_ids: Collection[str],
    *,
    revisions: Mapping[str, str] | None = None,
) -> set[UUID]:
    """The runs with a finished call that holds no current sealed verdict of one of
    ``config_ids``: never graded, a grading that failed or was put back, one still
    pending, an eval added since, or a verdict from an earlier evaluator revision.
    Derived, never stored; empty for no evals or no finished call. A winner's grading
    tops these up, and their hold keeps their evals."""
    if not config_ids:
        return set()
    return _lacking(_graded_calls(runs), config_ids, revisions=revisions)


def _arms_match_revisions(
    base_calls: Iterable[tuple[Any, dict[str, Any]]],
    final_calls: Iterable[tuple[Any, dict[str, Any]]],
    config_ids: Collection[str],
) -> bool:
    """True when every billed eval has a single matching revision across both arms.
    Legacy rows without a recorded ``eval_revision`` (``None``) are treated as
    unknown and compatible, matching ``is_current_verdict``."""
    for config_id in config_ids:
        base_revs = {
            rev
            for _, outputs in base_calls
            if is_sealed_verdict(outputs.get(config_id))
            and (rev := stored_eval_revision(outputs.get(config_id))) is not None
        }
        final_revs = {
            rev
            for _, outputs in final_calls
            if is_sealed_verdict(outputs.get(config_id))
            and (rev := stored_eval_revision(outputs.get(config_id))) is not None
        }
        if not base_revs or not final_revs:
            continue
        if len(base_revs) != 1 or base_revs != final_revs:
            return False
    return True


def _pool_revision_trials(
    by_rev: Mapping[str | None, Mapping[str, list[int]]],
    chosen_rev: str | None,
) -> dict[str, list[int]]:
    """Combine trials recorded under ``chosen_rev`` with legacy unversioned (``None``) rows."""
    combined: dict[str, list[int]] = {}
    revs: tuple[str | None, ...] = (None,) if chosen_rev is None else (chosen_rev, None)
    for rev in revs:
        for scenario_key, (passed, judged) in by_rev.get(rev, {}).items():
            bucket = combined.setdefault(scenario_key, [0, 0])
            bucket[0] += passed
            bucket[1] += judged
    return combined


def eval_review(fix_run: AgentFixRun) -> EvalReview:
    """The platform evals the winner does worse on than the base version, on the scenarios
    both ran, and how far their grading is. A fix grades only its winner's final check and
    the baseline, so these are all it compares. They do not decide its verdict; the person
    who ships it reads them, once no grading is pending."""
    winner = fix_winner(fix_run)
    if winner is None:
        return EvalReview(grading=EvalGrading.NONE)
    run_test_id = fix_run.environment.run_test_id
    base, final = graded_check_runs(fix_run, winner)
    billed = set(runnable_eval_config_ids(run_test_id))
    base_calls, final_calls = _graded_calls(base), _graded_calls(final)
    calls = base_calls + final_calls
    rows = [outputs.get(one) for _, outputs in calls for one in billed]
    scoring = TestExecution.objects.filter(
        id__in=[run.test_execution_id for run in (*base, *final)],
        status=TestExecution.ExecutionStatus.EVALUATING,
    ).exists()
    if scoring or any(is_pending_placeholder(row) for row in rows):
        return EvalReview(grading=EvalGrading.PENDING)
    evals = live_eval_specs(run_test_id)
    revisions = {
        config_id: eval_config_revision(live.config)
        for config_id, live in evals.items()
    }
    mine = _eval_trials([run.id for run in final], evals)
    theirs = _eval_trials([run.id for run in base], evals)
    warnings = []
    for config_id, live in evals.items():
        mine_by_rev = mine[config_id]
        theirs_by_rev = theirs[config_id]
        if not mine_by_rev or not theirs_by_rev:
            continue
        current_rev = revisions[config_id]
        mine_real = {rev for rev in mine_by_rev if rev is not None}
        theirs_real = {rev for rev in theirs_by_rev if rev is not None}
        if mine_real and theirs_real:
            matching_revs = mine_real & theirs_real
            if not matching_revs:
                continue
            chosen_rev: str | None = (
                current_rev
                if current_rev in matching_revs
                else sorted(matching_revs)[0]
            )
        else:
            known_revs = mine_real | theirs_real
            if not known_revs:
                chosen_rev = None
            else:
                chosen_rev = (
                    current_rev if current_rev in known_revs else sorted(known_revs)[0]
                )
        mine_trials = _pool_revision_trials(mine_by_rev, chosen_rev)
        theirs_trials = _pool_revision_trials(theirs_by_rev, chosen_rev)
        shared = mine_trials.keys() & theirs_trials.keys()
        passed, trials = _pooled(mine_trials, shared)
        base_passed, base_trials = _pooled(theirs_trials, shared)
        if verdict(passed, trials, base_passed, base_trials)[0] == REGRESSED:
            warnings.append(
                EvalWarning(
                    name=live.config.name,
                    pass_rate=passed / trials,
                    base_pass_rate=base_passed / base_trials,
                    trials=trials,
                    base_trials=base_trials,
                )
            )
    # Grading with an arm that has no graded call, or with arms graded on different
    # evaluator revisions, compared nothing apples-to-apples: it is not done.
    compared_both = not billed or (
        bool(base_calls and final_calls)
        and _arms_match_revisions(base_calls, final_calls, billed)
    )
    # Done is what a winner's grading reads as nothing left to top up (runs_lacking_verdicts).
    return EvalReview(
        grading=(
            EvalGrading.DONE
            if compared_both and not _lacking(calls, billed, revisions=revisions)
            else EvalGrading.INCOMPLETE
        ),
        warnings=warnings,
        compared=len(evals),
    )


def listed_epochs(
    environments: QuerySet[HostedHarnessJob],
    *,
    states: list[str] | None = None,
    search: str | None = None,
    agent_definition_id: UUID | None = None,
) -> QuerySet[AgentFixRun]:
    """The epochs of ``environments`` a list shows. With ``states``, only those in them;
    with ``agent_definition_id``, only epochs for that agent; with ``search``, only those
    whose environment's name, as the Environments list searches it, or whose agent's name
    holds it."""
    fixes = AgentFixRun.no_workspace_objects.filter(environment__in=environments)
    if agent_definition_id is not None:
        fixes = fixes.filter(
            base_agent_version__agent_definition_id=agent_definition_id
        )
    if states:
        fixes = fixes.filter(state__in=states)
    term = (search or "").strip()
    if term:
        # An epoch belongs to its pinned agent, even if the environment changed hands.
        matching_environments = filter_for_list(
            environments, search=term, search_agent_name=False
        )
        fixes = fixes.filter(
            Q(environment__in=matching_environments.values("id"))
            | Q(base_agent_version__agent_definition__agent_name__icontains=term)
        )
    return fixes


def epoch_environments(
    environments: QuerySet[HostedHarnessJob],
    *,
    agent_definition_id: UUID | None = None,
) -> list[dict[str, Any]]:
    """The ``environments`` that have an epoch, newest first, as a list's Environment filter
    offers them: all of them, whichever page, state or search the list is on. With
    ``agent_definition_id``, only the environments that have an epoch for that agent."""
    epoch_filter = AgentFixRun.no_workspace_objects.filter(
        environment_id=OuterRef("pk")
    )
    if agent_definition_id is not None:
        epoch_filter = epoch_filter.filter(
            base_agent_version__agent_definition_id=agent_definition_id
        )
    with_epochs = Exists(epoch_filter)
    return environment_menu(
        environments.filter(with_epochs).order_by("-created_at", "-id")
    )


def fix_runs_for_list(fixes: QuerySet[AgentFixRun]) -> QuerySet[AgentFixRun]:
    """``fixes`` (from listed_epochs) newest first, with what a list row reads."""
    return fix_runs_for_read(
        fixes.select_related("base_agent_version", "source_run")
        # The id breaks ties, so a page holds still while fixes are added.
        .order_by("-created_at", "-id")
    )


def epoch_counts(
    fixes: QuerySet[AgentFixRun], environment_ids: Collection[UUID]
) -> dict[UUID, int]:
    """How many of ``fixes`` each of ``environment_ids`` has, across every page: what an
    environment's group on a list says, when one page holds only some of them."""
    return dict(
        fixes.filter(environment_id__in=environment_ids)
        .order_by()
        .values("environment_id")
        .annotate(n=Count("id"))
        .values_list("environment_id", "n")
    )


SURFACE_LABELS = {
    Surface.PROMPT: "Instructions",
    Surface.TOOLS: "Tools",
    Surface.SETTINGS: "Settings",
    Surface.CODE: "Code",
}
# What the launch form starts from: Prompt and Tools only, within 1,500 credits and
# the time default_max_minutes gives the run's suite.
DEFAULT_SURFACES = list(DEFAULT_AGENT_SURFACES)
DEFAULT_BUDGET_CREDITS = DEFAULT_AGENT_BUDGET_CREDITS
DEFAULT_MAX_MINUTES = 180


def default_max_minutes(cases: int) -> int:
    """A fix's default time limit for a suite of ``cases`` scenarios: Reproduce and Verify run
    every one. Three hours up to 30 cases, then 4 minutes a case (5 hours at 60), within
    the limit a launch accepts."""
    return min(MAX_MINUTES_MAX, max(DEFAULT_MAX_MINUTES, 60 + 4 * cases))


# Match on a nested required key so JSON `null` stored on regular Epochs never matches.
VERIFY_CHANGE_Q = Q(request__verify_change__number__isnull=False)
RECHECK_Q = Q(request__recheck__source_fix_run_id__isnull=False)
ENGINE_SLOT_Q = ~(VERIFY_CHANGE_Q | RECHECK_Q)

# Platform-fault failure codes excluded from the org's monthly run quota.
# Matches frontend OUR_FAILURES (frontend/src/api/simulate-environments/fixRuns.js),
# plus "fix_queue_timeout" which the frontend special-cases separately.
PLATFORM_FAILURE_CODES = frozenset(
    {
        "fix_engine_failed",
        "fix_engine_died",
        "fix_recheck_prepare_failed",
        "fix_sandbox_failed",
        "fix_sandbox_unavailable",
        "fix_verify_unavailable",
        "fix_watch_failed",
        "fix_workflow_lost",
        "fix_dispatch_failed",
        "fix_variations_failed",
        "fix_variations_timeout",
        "public_base_url_missing",
        "scheduler_unavailable",
        "fix_queue_timeout",
    }
)


@dataclass(frozen=True)
class OrgEpochQuotaUsage:
    """Live Epoch slot counts and current UTC-month run and spend totals for an org."""

    running_count: int
    queued_count: int
    monthly_runs_used: int
    monthly_spend_usd: Decimal


def org_epoch_quota_usage(
    organization_id: UUID | str, *, now: datetime | None = None
) -> OrgEpochQuotaUsage:
    """Compute active slots, monthly run count, and monthly spend (actual + active reserve)."""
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
    closed_rows = with_spend(
        base.filter(created_at__gte=month_start, created_at__lt=next_month_start)
        .exclude(state__in=AgentFixRun.ACTIVE_STATES)
        .only("id", "spent_usd", "engine_notes")
    )
    closed_spend = sum(
        (Decimal(getattr(row, "fix_spent_usd", None) or 0) for row in closed_rows),
        Decimal(0),
    )
    active_rows = with_spend(
        base.filter(state__in=AgentFixRun.ACTIVE_STATES).only(
            "id", "spent_usd", "request", "engine_notes"
        )
    )
    active_spend = Decimal(0)
    for row in active_rows:
        committed = Decimal(getattr(row, "committed_usd", None) or 0)
        req_budget = Decimal(str((row.request or {}).get("budget_usd") or 0))
        active_spend += max(committed, req_budget)
    return OrgEpochQuotaUsage(
        running_count=int(slot_counts["running"] or 0),
        queued_count=int(slot_counts["queued"] or 0),
        monthly_runs_used=monthly_runs_used,
        monthly_spend_usd=closed_spend + active_spend,
    )


def _format_credits(value: Decimal | int | float) -> str:
    dec = Decimal(str(value)).quantize(Decimal("0.01"))
    if dec == dec.to_integral_value():
        return f"{int(dec):,}"
    return f"{dec:,.2f}".rstrip("0").rstrip(".")


def org_epoch_quotas(
    organization_id: UUID | str,
    *,
    limits: EpochOrgLimits | None = None,
    usage: OrgEpochQuotaUsage | None = None,
) -> LaunchOrgQuotas:
    """Build the serialized org quota snapshot for launch options."""
    resolved_limits = limits or epoch_org_limits(str(organization_id))
    resolved_usage = usage or org_epoch_quota_usage(organization_id)
    spent_credits = shown_credits(resolved_usage.monthly_spend_usd)
    remaining_credits: float | None = None
    if resolved_limits.monthly_spend_credits >= 0:
        remaining_credits = float(
            max(
                Decimal(0),
                Decimal(resolved_limits.monthly_spend_credits) - spent_credits,
            )
        )
    return LaunchOrgQuotas(
        running=resolved_usage.running_count,
        max_running=resolved_limits.max_running,
        queued=resolved_usage.queued_count,
        max_queued=resolved_limits.max_queued,
        monthly_runs_used=resolved_usage.monthly_runs_used,
        monthly_runs_limit=resolved_limits.monthly_runs,
        monthly_spend_credits=float(spent_credits),
        monthly_spend_limit_credits=resolved_limits.monthly_spend_credits,
        remaining_spend_credits=remaining_credits,
    )


def org_epoch_admission_blocker(
    organization_id: UUID | str,
    *,
    requested_budget_usd: Decimal | float | None = None,
    count_queue: bool = True,
    count_monthly_runs: bool = True,
    check_rate: bool = True,
    consume_rate: bool = False,
    limits: EpochOrgLimits | None = None,
    usage: OrgEpochQuotaUsage | None = None,
) -> HostedHarnessError | None:
    """Return the first org-level Epoch quota, spend cap, queue depth, or rate-limit refusal."""
    resolved_limits = limits or epoch_org_limits(str(organization_id))
    resolved_usage = usage or org_epoch_quota_usage(organization_id)

    if count_monthly_runs and resolved_limits.monthly_runs >= 0:
        if resolved_limits.monthly_runs == 0 or (
            resolved_usage.monthly_runs_used >= resolved_limits.monthly_runs
        ):
            return HostedHarnessError(
                "fix_org_monthly_quota_exceeded",
                f"Your plan includes {resolved_limits.monthly_runs} epochs per month"
                f" ({resolved_usage.monthly_runs_used} used). Upgrade your plan or wait"
                " until next month.",
                status_code=402,
                details={
                    "used": resolved_usage.monthly_runs_used,
                    "limit": resolved_limits.monthly_runs,
                    "upgrade_required": True,
                },
            )

    if resolved_limits.monthly_spend_credits >= 0:
        used_credits_dec = credits_decimal(resolved_usage.monthly_spend_usd)
        limit_credits = resolved_limits.monthly_spend_credits
        remaining_dec = max(Decimal(0), Decimal(limit_credits) - used_credits_dec)
        if requested_budget_usd is None:
            if used_credits_dec >= Decimal(limit_credits):
                return HostedHarnessError(
                    "fix_org_spend_cap_exceeded",
                    f"This epoch exceeds your organization's {limit_credits:,}-credit"
                    " monthly epoch limit (0 credits left). Lower the budget or raise"
                    " your limit.",
                    status_code=402,
                    details={
                        "used_credits": float(used_credits_dec),
                        "requested_credits": 0,
                        "limit_credits": limit_credits,
                        "remaining_credits": float(remaining_dec),
                    },
                )
        else:
            requested_dec = Decimal(str(requested_budget_usd))
            projected_credits = credits_decimal(
                resolved_usage.monthly_spend_usd + requested_dec
            )
            if projected_credits > Decimal(limit_credits):
                requested_credits = credits_decimal(requested_dec)
                return HostedHarnessError(
                    "fix_org_spend_cap_exceeded",
                    f"This epoch ({_format_credits(requested_credits)} credits) exceeds your"
                    f" organization's {limit_credits:,}-credit monthly epoch limit"
                    f" ({_format_credits(remaining_dec)} credits left). Lower the"
                    " budget or raise your limit.",
                    status_code=402,
                    details={
                        "used_credits": float(used_credits_dec),
                        "requested_credits": float(requested_credits),
                        "limit_credits": limit_credits,
                        "remaining_credits": float(remaining_dec),
                    },
                )

    if (
        count_queue
        and resolved_limits.max_queued >= 0
        and resolved_usage.queued_count >= resolved_limits.max_queued
    ):
        return HostedHarnessError(
            "fix_org_queue_limit_exceeded",
            f"Your organization already has {resolved_usage.queued_count} queued"
            f" epochs (limit {resolved_limits.max_queued}). Wait for one to start or"
            " stop a queued epoch.",
            status_code=429,
            retryable=True,
            details={
                "queued": resolved_usage.queued_count,
                "limit": resolved_limits.max_queued,
            },
        )

    if check_rate:
        rate = check_epoch_start_rate(str(organization_id), consume=consume_rate)
        if not rate.allowed:
            minutes = max(1, math.ceil(rate.retry_after / 60))
            return HostedHarnessError(
                "fix_start_rate_limited",
                f"Too many epochs started this hour ({rate.limit}/hr). Try again in"
                f" {minutes} min.",
                status_code=429,
                retryable=True,
                details={
                    "limit": rate.limit,
                    "retry_after_seconds": rate.retry_after,
                },
            )

    return None


def launch_blocker(
    source_run: HostedHarnessJob,
    *,
    usage: bool = True,
    tree_check: TreeCheck | None = None,
    defer_tree: bool = False,
    quota_limits: EpochOrgLimits | None = None,
    quota_usage: OrgEpochQuotaUsage | None = None,
) -> HostedHarnessError | None:
    """What would refuse a fix from this run now, in the order launch checks it; None
    when nothing would. Launch checks usage itself, to answer with the usage refusal."""
    if source_run.state not in FINISHED_RUN_STATES:
        return HostedHarnessError(
            "fix_source_running",
            "This run is still going. Run an epoch once it finishes.",
            status_code=409,
        )
    environment = source_run.environment
    if environment is None:
        # As launch_fix_run and variations_blocker refuse one.
        return HostedHarnessError(
            "fix_source_not_a_run", "Epoch starts from a run", status_code=422
        )
    if blocked := agent_blocker(environment):
        return blocked
    if (
        environment.environment_version_id is None
        and environment.state != HostedHarnessJob.State.COMPLETED
    ):
        if blocked := environment_state_blocker(environment):
            return blocked
    if blocked := unversioned_blocker(environment):
        return blocked
    if blocked := active_fix_blocker(environment):
        return blocked
    # An issue's baseline holds the environment for the epoch launched from it.
    measuring = (
        AgentFixIssueJob.no_workspace_objects.filter(
            environment=source_run.environment,
            baseline_run__isnull=False,
            fix_run__isnull=True,
            ending__isnull=True,
        )
        .exclude(baseline_run=source_run)
        .select_related("evidence_import__source_issue")
        .first()
    )
    if measuring is not None:
        # selectors.agent_fix_issue imports this module.
        from simulate.selectors.agent_fix_issue import live_issue

        issue = live_issue(measuring.evidence_import.source_issue)
        if issue is None:
            # An import's epoch, or a gone issue's: no page to link.
            return HostedHarnessError(
                "issue_epoch_measuring",
                "An epoch is starting in this environment. Wait for it to start.",
                status_code=409,
            )
        return HostedHarnessError(
            "issue_epoch_measuring",
            "An epoch from an Error Feed issue is starting in this environment. Wait"
            " for it, or open it.",
            status_code=409,
            # Its issue's page shows it, as the issue's own refusal links it.
            details={"cluster_id": issue.cluster_id},
        )
    if usage:
        if blocked := usage_blocker(source_run):
            return blocked
        if blocked := org_epoch_admission_blocker(
            source_run.organization_id,
            consume_rate=False,
            limits=quota_limits,
            usage=quota_usage,
        ):
            return blocked
    # The form reads metadata only. Direct launches check the tree once, after
    # local validation; a job that already checked must still match its source.
    if tree_check is not None:
        if blocked := tree_check.blocker(run_tree(source_run)):
            return blocked
    elif not defer_tree:
        if blocked := tree_blocker(source_run):
            return blocked
    return None


def usage_blocker(source_run: HostedHarnessJob) -> HostedHarnessError | None:
    """The refusal when the organization cannot spend on an Epoch; None when allowed."""
    decision = check_harness_action(str(source_run.organization_id), "agent_fix")
    if not decision["allowed"]:
        return HostedHarnessError(
            "usage_limit",
            decision.get("reason") or "AI credits are used up",
            status_code=402,
        )
    return None


def active_fix_blocker(environment: HostedHarnessJob) -> HostedHarnessError | None:
    """The refusal while an Epoch is already running in the environment: one at a time."""
    active = (
        AgentFixRun.no_workspace_objects.filter(
            environment=environment, state__in=AgentFixRun.ACTIVE_STATES
        )
        .order_by("-created_at", "-id")
        .values_list("id", "environment_id")
        .first()
    )
    if active is None:
        return None
    fix_run_id, environment_id = active
    return HostedHarnessError(
        "fix_run_active",
        "An epoch is already running in this environment. Open it, or wait for it to"
        " finish.",
        status_code=409,
        details={
            "fix_run_id": str(fix_run_id),
            "environment_id": str(environment_id),
        },
    )


HELD_BACK_MIN_CASES = HELD_BACK_VERIFIED_MIN * HELD_BACK_SHARE


def split_held_back(
    seed: str,
    failing: Mapping[str, list[str]],
    parents: Mapping[str, str] | None = None,
    *,
    held: Collection[str] = (),
    excluded: Collection[str] = (),
) -> list[str]:
    """The failing cases the worker never sees, so the verdict can prove the fix holds beyond
    the cases it was made on: one in three, picked by a stable hash of ``seed`` and the key,
    and never the last cases left to search on for a failing sub-goal. None below twelve.

    A variation (a key of ``parents``) goes with the case it varies: a case and its
    variations are held back together or not at all.

    ``held`` names cases already held back for another reason (with a case go its
    variations). They still count towards the floor of twelve and the one in three, so
    the sample takes only what is left of that share; it never picks them, and they are
    not left to search on, so a sampled case always leaves another, unheld one for each
    sub-goal it fails. ``excluded`` names cases earlier Epochs already searched (with
    their variations): they count towards the floor and share and stay searchable for
    sub-goal coverage, but are never sampled into held-back."""
    parents = parents or {}
    cases = [key for key, names in failing.items() if names]
    if len(cases) < HELD_BACK_MIN_CASES:
        return []
    already = {key for key in cases if key in held or parents.get(key, key) in held}
    prior_searched = {
        key for key in cases if key in excluded or parents.get(key, key) in excluded
    }
    quota = len(cases) // HELD_BACK_SHARE - len(already)
    families: dict[str, list[str]] = {}
    for key in cases:
        if key not in already and key not in prior_searched:
            families.setdefault(parents.get(key, key), []).append(key)
    searched = Counter(
        name for key in cases if key not in already for name in failing[key]
    )
    picked: list[str] = []
    for parent in sorted(
        families, key=lambda key: sha256(f"{seed}:{key}".encode()).hexdigest()
    ):
        if len(picked) >= quota:
            break
        family = families[parent]
        names = Counter(name for key in family for name in failing[key])
        if len(picked) + len(family) <= quota and all(
            searched[name] > count for name, count in names.items()
        ):
            picked.extend(family)
            searched.subtract(names)
    return picked


@dataclass(frozen=True)
class SplitHistory:
    """Scenario keys earlier Epochs on an environment held back or searched."""

    held: frozenset[str] = frozenset()
    searched: frozenset[str] = frozenset()

    @property
    def carried(self) -> frozenset[str]:
        """Keys held back by an earlier Epoch that no earlier Epoch searched."""
        return self.held - self.searched


def split_seed(source_run: HostedHarnessJob) -> str:
    """Stable hash seed for an unlocked run's held-back sample: its environment, so
    different runs of the same environment pick the same split."""
    return str(source_run.environment_id or source_run.id)


def environment_split_history(
    environment_id: UUID | None, *, exclude_fix_run_id: UUID | None = None
) -> SplitHistory:
    """Every scenario key earlier Epochs on ``environment_id`` held back, and every key
    they searched (normalized to parent keys when variations ran).

    Uses ``_base_manager`` so soft-deleted Epochs still guard their held-back cases.
    Outside attempts, verify-change runs, and Epochs that ended as ``TOO_FEW_CASES``
    never ran the improver's search and are ignored. Settled ``FAILED``, ``STOPPED``,
    and ``NOT_REPRODUCED`` Epochs conservatively keep their recorded split because
    their engine may already have read searched targets; runs still in
    ``variations_pending`` contribute only their held-back keys."""
    if environment_id is None:
        return SplitHistory()
    rows = AgentFixRun._base_manager.filter(environment_id=environment_id)
    if exclude_fix_run_id is not None:
        rows = rows.exclude(id=exclude_fix_run_id)
    held: set[str] = set()
    searched: set[str] = set()
    for state, request in rows.values_list("state", "request"):
        if not isinstance(request, Mapping):
            continue
        if (
            request.get("outside_candidate") is not None
            or request.get("verify_change") is not None
            or state == AgentFixRun.State.TOO_FEW_CASES
        ):
            continue
        parents = request.get("variation_parents") or {}
        run_held = {
            parents.get(key, key)
            for key in (request.get("held_back_scenario_keys") or ())
        }
        held.update(run_held)
        if request.get("variations_pending"):
            continue
        run_targets = {
            parents.get(key, key) for key in (request.get("target_scenario_keys") or ())
        }
        searched.update(run_targets - run_held)
    return SplitHistory(held=frozenset(held), searched=frozenset(searched))


def carried_held_back_keys(
    environment_id: UUID | None, *, exclude_fix_run_id: UUID | None = None
) -> frozenset[str]:
    """Scenario keys held back by earlier Epochs on ``environment_id`` that no earlier
    Epoch searched: a later unlocked Epoch never searches or protects them."""
    return environment_split_history(
        environment_id, exclude_fix_run_id=exclude_fix_run_id
    ).carried


def unlocked_held_back(
    seed: str,
    failing: Mapping[str, list[str]],
    tested: Collection[str],
    parents: Mapping[str, str] | None = None,
    *,
    excluded: Collection[str] = (),
) -> list[str]:
    """Off a locked version: every failing case in ``tested`` (cases an earlier lock
    tested or an earlier Epoch held back), with its variations (keys of ``parents``),
    however few, then ``split_held_back``'s sample of the other failing cases (never
    sampling ``excluded``, cases earlier Epochs already searched). The sample is sized
    against every failing case, so its floor of twelve and its one in three count
    ``tested`` and ``excluded`` too, and it takes only what ``tested`` leaves of that
    share. It never takes the last searchable case of a failing sub-goal: a held-back
    case is never searched on. With nothing in ``tested`` or ``excluded``, it is
    ``split_held_back``'s sample of every failing case, as before. When ``tested`` and
    the sample together would hold back every failing case, only ``tested`` is held
    back, so something is left to learn from."""
    parents = parents or {}
    held_set = set(tested) - set(excluded)
    held = [
        key
        for key, names in failing.items()
        if names and (key in held_set or parents.get(key, key) in held_set)
    ]
    if not held and not excluded:
        return (
            split_held_back(seed, failing, parents)
            if parents
            else split_held_back(seed, failing)
        )
    sample = (
        split_held_back(seed, failing, parents, held=held, excluded=excluded)
        if excluded
        else split_held_back(seed, failing, parents, held=held)
    )
    combined = list(dict.fromkeys([*held, *sample]))
    if all(key in combined for key, names in failing.items() if names):
        # The forced cases and the sample together would leave nothing to learn from:
        # the forced cases stay held back and prove the fix; the sample is dropped.
        return held
    return combined


def held_back_keys(
    source_run: HostedHarnessJob,
    failing: Mapping[str, list[str]],
    locked_version: "LockedVersionSplits | None",
    *,
    parents: Mapping[str, str] | None = None,
    exclude_fix_run_id: UUID | None = None,
    extra_held: Collection[str] = (),
    history: SplitHistory | None = None,
    earlier_tested: Collection[str] | None = None,
) -> list[str]:
    """The failing cases the worker never sees. On a run of a locked version they are the
    failing cases of its test split, however few. On any other run, they are the failing
    cases an earlier lock tested or earlier Epochs on the same environment held back
    (carried forward so a later Epoch never searches them), plus ``split_held_back``'s
    environment-seeded sample of new failing cases (never sampling cases earlier Epochs
    searched)."""
    if locked_version is None:
        from simulate.services.harness_versioning.locked_versions import (
            earlier_test_keys,
        )

        resolved = (
            history
            if history is not None
            else environment_split_history(
                source_run.environment_id, exclude_fix_run_id=exclude_fix_run_id
            )
        )
        tested = (
            earlier_test_keys(source_run)
            if earlier_tested is None
            else frozenset(earlier_tested)
        )
        # Anything an earlier lock tested or this launch explicitly held back stays held
        # back even if an earlier run's history overlaps it.
        extra = frozenset(extra_held)
        forced = tested | resolved.carried | extra
        return unlocked_held_back(
            split_seed(source_run),
            failing,
            forced,
            parents,
            excluded=resolved.searched - tested - extra,
        )
    return [
        key
        for key, names in failing.items()
        if names and key in locked_version.test_keys
    ]


def agent_blocker(environment: HostedHarnessJob) -> HostedHarnessError | None:
    """Why Epoch can't change the environment's agent here, checked first on every way
    an epoch starts: an agent no kind can change, then a deployment that can't change it.
    Read without the agent version, which unversioned_blocker asks for."""
    kind = pickable_kind(environment)
    if kind is None:
        return not_editable()
    try:
        kind.require_available()
    except HostedHarnessError as exc:
        return exc
    return None


def unversioned_blocker(environment: HostedHarnessJob) -> HostedHarnessError | None:
    """An environment with no agent version (made before they were kept, or its version
    was deleted) has none for an epoch to change, and every later step works on it. More
    scenarios may pin one, but no later chat, edit or extend saves the first environment
    versions drafting needs; a new environment's build makes both."""
    if environment.agent_version_id is not None:
        return None
    return HostedHarnessError(
        "environment_agent_unversioned",
        "This environment has no saved version of its agent, so Epoch can't change"
        " it. Build a new environment from the same upload or GitHub repository,"
        " then Run Epoch there.",
        status_code=422,
    )


def environment_state_blocker(
    environment: HostedHarnessJob,
) -> HostedHarnessError | None:
    """Why the environment can't take an epoch's work now by its own state, in words that
    say what to do; None when it can. An environment is built once its first build saved
    its versions: before that its build is running or did not finish, and after it an
    update (a rebuild, more scenarios, or a re-run of its calls) is. More scenarios run
    the environment again, so its state says so; a settled environment's leftover
    ``scenario_extend`` marker is not an update. A settled one with no agent version
    answers unversioned_blocker."""
    from simulate.services.harness_versioning import drafts

    built = environment.environment_version_id is not None
    ended = environment.state in (
        HostedHarnessJob.State.FAILED,
        HostedHarnessJob.State.CANCELED,
    )
    if not built and ended:
        return HostedHarnessError(
            "environment_build_failed",
            "This environment's build didn't finish. Open the environment to build it"
            " again, then Run Epoch.",
            status_code=409,
        )
    if not built and environment.state != HostedHarnessJob.State.COMPLETED:
        return HostedHarnessError(
            "environment_not_built",
            "This environment is still being built. Run Epoch once its build finishes.",
            status_code=409,
        )
    if built and ended:
        return HostedHarnessError(
            "environment_update_failed",
            "This environment's last update didn't finish. Open the environment to run"
            " it again, then Run Epoch.",
            status_code=409,
        )
    if blocked := unversioned_blocker(environment):
        return blocked
    if not built:
        # Built before versions were saved: the checks after this one say why.
        return None
    updating = environment.state != HostedHarnessJob.State.COMPLETED
    if not updating:
        try:
            drafts.require_no_rebuild(environment)
        except HostedHarnessError:
            updating = True
    if updating:
        return HostedHarnessError(
            "environment_updating",
            "This environment is updating. Run Epoch once the update finishes.",
            status_code=409,
        )
    return None


# What a pull request still needs, said before launch: the route's own refusal offers the
# patch, which exists only once there is a winner.
_SHIP_BEFORE_LAUNCH = {
    "fix_github_not_connected": "This agent version isn't connected through the Future"
    " AGI GitHub App. To get pull requests, connect GitHub, update the agent from its"
    " repository, and run Epoch on the new version.",
    "github_installation_not_connected": "GitHub isn't connected in Settings >"
    " Integrations. Reconnect GitHub to open pull requests.",
    "fix_github_commit_unknown": "The commit this run checked out isn't known, so a"
    " pull request can't be opened from it.",
    "github_repository_invalid": "The agent's repository name can't be read, so a pull"
    " request can't be opened.",
}


def _agent_runtime(agent_version_id: Any) -> HarnessAgentVersionRuntime | None:
    return HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version_id=agent_version_id
    ).first()


def github_ship_source(
    agent_version_id: Any,
    run: HostedHarnessJob | None,
    *,
    organization_id: UUID | None = None,
    workspace_id: UUID | None = None,
) -> tuple[str, str, str, str]:
    """The installation, repository, ref and commit a pull request for this GitHub agent
    version opens from ``run``'s checkout, or the refusal."""
    return _pull_request_source(
        _agent_runtime(agent_version_id),
        run,
        before_run=False,
        organization_id=organization_id,
        workspace_id=workspace_id,
    )


def _pull_request_source(
    runtime: HarnessAgentVersionRuntime | None,
    run: HostedHarnessJob | None,
    *,
    before_run: bool,
    organization_id: UUID | None = None,
    workspace_id: UUID | None = None,
) -> tuple[str, str, str, str]:
    """``github_ship_source`` from the version's runtime, read once. ``before_run``, before
    the run a fix starts from exists, reads no commit and gives it back empty."""
    access = (
        (runtime.agent_payload or {}).get("source_access") or {}
        if runtime is not None
        and runtime.source_kind == HarnessAgentVersionRuntime.SourceKind.GITHUB
        else {}
    )
    installation_id = str(access.get("installation_id") or "")
    if runtime is None or not installation_id:
        raise HostedHarnessError(
            "fix_github_not_connected",
            "A pull request needs the agent's repository connected through the Future AGI"
            " GitHub App; download the patch instead",
            status_code=422,
        )
    from integrations.services.github_app import installation_connected

    org_id = organization_id
    if org_id is None:
        org_id = run.organization_id if run is not None else runtime.organization_id
    ws_id = workspace_id
    if ws_id is None and run is not None:
        ws_id = run.workspace_id
    if ws_id is None:
        ws_id = runtime.workspace_id
    if not installation_connected(
        organization_id=org_id,
        workspace_id=ws_id,
        installation_id=installation_id,
    ):
        raise HostedHarnessError(
            "github_installation_not_connected",
            "Connect GitHub in Settings > Integrations before opening a pull"
            " request; download the patch instead",
            status_code=422,
        )
    source = runtime.source or {}
    repository = str(source.get("repository") or "")
    if not safe_repository(repository):
        raise HostedHarnessError(
            "github_repository_invalid", "invalid GitHub repository", status_code=422
        )
    commit = ""
    if not before_run:
        run_source = ((run.payload if run else None) or {}).get("source") or {}
        commit = str(run_source.get("commit_sha") or "")
        if not commit:
            # The patch was made on the commit the run checked out; a branch tip may differ.
            raise HostedHarnessError(
                "fix_github_commit_unknown",
                "the commit the run checked out is not known; download the patch instead",
                status_code=409,
            )
    return installation_id, repository, str(source.get("ref") or ""), commit


_SHIP_PATHS: dict[str, ShipPath] = {
    HarnessAgentVersionRuntime.SourceKind.GITHUB: ShipPath.PULL_REQUEST,
    HarnessAgentVersionRuntime.SourceKind.ARCHIVE: ShipPath.MAKE_DEFAULT,
}


def ship_readiness(
    agent_version_id: Any, run: HostedHarnessJob | None
) -> ShipReadiness | None:
    """How a winner of an epoch on this agent version, from ``run`` or from a run still to
    come (None), would ship: a GitHub agent's as a pull request, with why one couldn't open
    now; an uploaded one's as the default. None for an agent Epoch can't change."""
    runtime = _agent_runtime(agent_version_id)
    path = _SHIP_PATHS.get(runtime.source_kind) if runtime else None
    if path != ShipPath.PULL_REQUEST:
        return ShipReadiness(path=path) if path else None
    try:
        _pull_request_source(runtime, run, before_run=run is None)
    except HostedHarnessError as exc:
        return ShipReadiness(
            path=ShipPath.PULL_REQUEST,
            blocked=LaunchBlocked(
                code=exc.code, message=_SHIP_BEFORE_LAUNCH.get(exc.code, exc.message)
            ),
        )
    return ShipReadiness(path=ShipPath.PULL_REQUEST)


def fewest_failing_cases() -> int:
    """The fewest failing cases a fix starts from: kept at the base variation ratio
    (3 at the default floor of 12) so oversampling does not lower the starting
    failing-case minimum."""
    floor = settings.AGENT_FIX_MIN_FAILING_CASES
    return -(-floor // (1 + VARIATIONS_PER_CASE))


def verified_cases_min() -> int:
    """The fewest failing cases a fix that writes variations can end verified from. Its
    held-back cases must come from HELD_BACK_VERIFIED_MIN cases, held back each with its
    variations, within one in HELD_BACK_SHARE of all its cases; each searched case brings
    at most VARIATIONS_PER_CASE_MAX variations, so the cases kept to search on must hold
    at least (HELD_BACK_SHARE - 1) times what is held back."""
    held = HELD_BACK_VERIFIED_MIN
    return held + -(-(HELD_BACK_SHARE - 1) * held // (1 + VARIATIONS_PER_CASE_MAX))


_UNSAVED_WORDS = {"suite": "scenario", "environment": "setup"}


def unsaved_changes(pieces: Iterable[str]) -> str | None:
    """The unsaved changes the given draft pieces hold, in the words the user sees
    ("scenario", "setup", or both); None when there are none."""
    held = set(pieces)
    words = [word for piece, word in _UNSAVED_WORDS.items() if piece in held]
    return " and ".join(words) or None


def fresh_draft_pieces(environment: HostedHarnessJob) -> list[str]:
    """The pieces with an unsaved draft on the environment's current versions."""
    from simulate.services.harness_versioning import drafts

    return [
        piece
        for piece, ref in drafts.draft_refs(environment).items()
        if ref.id is not None
    ]


def variations_blocker(source_run: HostedHarnessJob) -> HostedHarnessError | None:
    """What would refuse a fix that first writes variations of its failing cases, on top of
    launch_blocker; None when nothing would. The environment's builder writes them in its
    chat's workspace, which holds any unsaved scenario or setup changes, so those must be
    saved or discarded first: the variations are written from the run's cases only."""
    environment = source_run.environment
    if environment is None:
        return HostedHarnessError(
            "fix_source_not_a_run", "Epoch starts from a run", status_code=422
        )
    # As launch_blocker says it: a run on an environment with no agent version is
    # unpinned too, and running it again would not change that.
    if blocked := agent_blocker(environment):
        return blocked
    if (
        environment.environment_version_id is None
        and environment.state != HostedHarnessJob.State.COMPLETED
    ):
        if blocked := environment_state_blocker(environment):
            return blocked
    if blocked := unversioned_blocker(environment):
        return blocked
    if source_run.suite_version_id is None or source_run.environment_version_id is None:
        return HostedHarnessError(
            "fix_variations_unpinned",
            "This run was made before versions were saved. Run the environment again,"
            " then run the epoch.",
            status_code=409,
        )
    if blocked := environment_state_blocker(environment):
        return blocked
    moved = variations_source_moved(environment, source_run)
    if moved is not None:
        return moved
    return environment_variations_blocker(environment)


def environment_variations_blocker(
    environment: HostedHarnessJob,
) -> HostedHarnessError | None:
    """What of the environment itself would stop its builder writing variations: its
    chat's saved files are gone, a rebuild is pending, or unsaved changes are open.
    A launch that writes variations asks it (variations_blocker), and so does Run
    Epoch from an issue before its baseline is paid for."""
    from simulate.services.harness_versioning import drafts

    if HostedHarnessConversation.no_workspace_objects.filter(
        job=environment, state=HostedHarnessConversation.State.RETIRED
    ).exists():
        return HostedHarnessError(
            "conversation_workspace_not_ready",
            "This environment's saved files are no longer available; rebuild it to"
            " write variations.",
            status_code=409,
        )
    try:
        drafts.require_no_rebuild(environment, piece="suite")
    except HostedHarnessError as exc:
        return exc
    if unsaved := unsaved_changes(fresh_draft_pieces(environment)):
        return HostedHarnessError(
            "fix_draft_open",
            f"This environment has unsaved {unsaved} changes. Save or discard them,"
            " then run Epoch.",
            status_code=409,
        )
    return None


def variations_source_moved(
    environment: HostedHarnessJob, source_run: HostedHarnessJob
) -> HostedHarnessError | None:
    """Why variations can't be written from this run now, if its environment's scenarios
    or setup moved since it ran: the builder writes them from the environment as it is,
    and the fix's suite holds the run's cases as they ran, so both must be one basis."""
    if (environment.suite_version_id, environment.environment_version_id) == (
        source_run.suite_version_id,
        source_run.environment_version_id,
    ):
        return None
    return HostedHarnessError(
        "fix_variations_source_moved",
        "The environment's scenarios or setup changed since this run. Run the"
        " environment again and start the epoch from that run: its variations are"
        " written from the cases as they ran.",
        status_code=409,
    )


def launch_surfaces(
    offered: Iterable[Surface],
    *,
    agent_surfaces: Collection[Surface] | None = None,
) -> list[LaunchSurface]:
    """Each part of an agent the launch form names, and whether an epoch may change it
    on this kind of agent under the agent's Constraints."""
    offered_set = set(offered)
    agent_set = set(agent_surfaces) if agent_surfaces is not None else offered_set
    rows: list[LaunchSurface] = []
    for surface, label in SURFACE_LABELS.items():
        if surface not in offered_set:
            rows.append(
                LaunchSurface(
                    id=surface,
                    label=label,
                    allowed=False,
                    reason=(
                        f"Epoch can't change the {label.lower()} of this kind of agent."
                    ),
                )
            )
        elif surface not in agent_set:
            rows.append(
                LaunchSurface(
                    id=surface,
                    label=label,
                    allowed=False,
                    reason="Off in this agent's Constraints.",
                )
            )
        else:
            rows.append(
                LaunchSurface(id=surface, label=label, allowed=True, reason=None)
            )
    return rows


def _kind_or_none(environment: HostedHarnessJob) -> AgentKind | None:
    try:
        return agent_kind(environment)
    except HostedHarnessError:
        return None


def launch_options(source_run: HostedHarnessJob) -> LaunchOptions:
    """Everything the launch form shows and prefills for a finished run of an environment."""
    # Imported here, as drafts is above.
    from simulate.services.harness_versioning.locked_versions import (
        earlier_test_keys,
        run_locked_version,
    )

    environment = source_run.environment
    kind = _kind_or_none(environment)
    version_id = (
        kind.base_version_id(source_run)
        if kind
        else source_run.agent_version_id or environment.agent_version_id
    )
    # None with no agent version on the run or its environment: launch_blocker says so.
    version = (
        AgentVersion.no_workspace_objects.select_related(
            "agent_definition__epoch_constraints_record", "harness_runtime"
        )
        .filter(id=version_id)
        .first()
    )
    scenarios = scenario_results(source_run)
    # A scenario an evidence import added offers Run Epoch from that evidence.
    origins = (
        evidence_origins(environment, [one.key for one in scenarios])
        if environment is not None
        else []
    )
    imported = {
        key: origin.import_id for origin in origins for key in origin.scenario_keys
    }
    locked_version = run_locked_version(source_run)
    earlier_tested: frozenset[str] = (
        frozenset() if locked_version else earlier_test_keys(source_run)
    )
    history = (
        environment_split_history(source_run.environment_id)
        if locked_version is None
        else SplitHistory()
    )
    # Off a locked version, a case an earlier lock tested still reads as test: a later
    # lock tests it again, so it is never suggested as must-pass.
    splits = (
        locked_version.splits
        if locked_version
        else dict.fromkeys(earlier_tested, TaskSplit.TEST.value)
    )
    scenarios = [
        one.model_copy(
            update={
                "evidence_import_id": imported.get(one.key),
                "split": splits.get(one.key),
            }
        )
        for one in scenarios
    ]
    targets = {
        one.key: one.failing_sub_goals for one in scenarios if one.failing_sub_goals
    }
    excluded_without_sub_goal_count = sum(
        1 for one in scenarios if one.passed is False and not one.failing_sub_goals
    )
    failing = len(targets)
    # Below the floor a fix's suite also holds the variations it writes.
    variations = failing * variations_per_case_for(
        failing, settings.AGENT_FIX_MIN_FAILING_CASES
    )
    constraints = read_epoch_constraints(
        version.agent_definition if version is not None else None
    )
    offered = kind.surfaces if kind else frozenset()
    agent_surfaces = set(constraints.surfaces)
    effective_surfaces = [one for one in constraints.surfaces if one in offered]
    number = (
        HostedHarnessJob.no_workspace_objects.filter(id=source_run.id)
        .annotate(number=run_number())
        .values_list("number", flat=True)
        .first()
    )
    environment_version = (
        source_run.environment_version or environment.environment_version
    )
    quota_limits = epoch_org_limits(str(source_run.organization_id))
    quota_usage = org_epoch_quota_usage(source_run.organization_id)
    blocked = launch_blocker(
        source_run, quota_limits=quota_limits, quota_usage=quota_usage
    )
    variations_blocked = variations_blocker(source_run)
    try:
        usage = source_run_usage(source_run)
    except HostedHarnessError as exc:
        # The launch would be refused the same way: the form says so, rather than call
        # the agent untraced.
        usage = {}
        blocked = blocked or exc
    if blocked is None:
        blocked = _source_run_result_blocker(scenarios, source_run=source_run)
    default_minutes = (
        constraints.max_minutes
        if constraints.max_minutes is not None
        else default_max_minutes(len(scenarios) + variations)
    )
    return LaunchOptions(
        source_run=LaunchSourceRun(
            id=str(source_run.test_execution_id),
            number=number,
            state=source_run.state,
            finished_at=source_run.terminal_at.isoformat()
            if source_run.terminal_at
            else None,
        ),
        environment=LaunchEnvironment(
            id=str(environment.id),
            name=environment_name(environment),
            version=environment_version.version_number if environment_version else None,
        ),
        agent=agent_identity(version) if version else None,
        scenarios=scenarios,
        suggested=LaunchSuggested(
            target_scenario_keys=[
                one.key for one in scenarios if one.failing_sub_goals
            ],
            # A test-split or carried held-back case can't be must-pass: the search
            # would learn from it.
            protected_scenario_keys=[
                one.key
                for one in scenarios
                if one.passed
                and one.split != TaskSplit.TEST.value
                and one.key not in history.carried
            ],
        ),
        surfaces=launch_surfaces(offered, agent_surfaces=agent_surfaces),
        defaults=LaunchDefaults(
            surfaces=effective_surfaces,
            locked_paths=list(constraints.locked_paths),
            budget_credits=constraints.budget_credits,
            max_minutes=default_minutes,
            allowed_models=models_called(usage),
            agent_cost_metered=bool(usage),
            agent_calls_unmeasured=bool(usage)
            and all(one.partial for one in usage.values()),
            reply_latency_margin_pct=constraints.reply_latency_margin_pct,
            cost_margin_pct=constraints.cost_margin_pct,
        ),
        limits=LaunchLimits(
            budget_credits_max=BUDGET_CREDITS_MAX,
            max_minutes_max=MAX_MINUTES_MAX,
            scenarios_min=fewest_failing_cases(),
            cases_min=settings.AGENT_FIX_MIN_FAILING_CASES,
            variations_per_case=VARIATIONS_PER_CASE,
            variations_per_case_max=VARIATIONS_PER_CASE_MAX,
            verified_cases_min=verified_cases_min(),
            scenarios_max=SCENARIOS_MAX,
        ),
        blocked=LaunchBlocked(
            code=blocked.code,
            message=blocked.message,
            cluster_id=(blocked.details or {}).get("cluster_id"),
        )
        if blocked
        else None,
        variations_blocked=LaunchBlocked(
            code=variations_blocked.code, message=variations_blocked.message
        )
        if variations_blocked
        else None,
        # As launch picks them for the suggested targets. On a locked pair they are the
        # failing cases of its test split, known now. Off one, with variations to write
        # first, they are picked after with the variations unless earlier Epochs already
        # held back some of these targets.
        held_back_scenario_keys=held_back_keys(
            source_run,
            targets,
            locked_version,
            history=history,
            earlier_tested=earlier_tested,
        )
        if locked_version or not variations or bool(history.carried & set(targets))
        else None,
        held_back_from="locked_version" if locked_version else "sample",
        locked_version_label=locked_version.label if locked_version else None,
        ship=ship_readiness(version_id, source_run),
        agent_constraints=constraints if version is not None else None,
        excluded_without_sub_goal_count=excluded_without_sub_goal_count,
        quotas=org_epoch_quotas(
            source_run.organization_id, limits=quota_limits, usage=quota_usage
        ),
    )


_FINISHED_CHECK_CALL_STATUSES = (
    CallExecution.CallStatus.COMPLETED,
    CallExecution.CallStatus.FAILED,
    CallExecution.CallStatus.CANCELLED,
)


def preload_variations_progress(
    fix_runs: Sequence[AgentFixRun],
) -> dict[UUID, VariationsProgress | None]:
    """Batch-load Step 1 variation progress for active runs on the variations step so
    list and detail reads stay free of N+1 queries."""
    active = [
        run
        for run in fix_runs
        if run.step == FixStep.VARIATIONS.value
        and run.state in AgentFixRun.ACTIVE_STATES
    ]
    if not active:
        return {}

    now = timezone.now()
    requests = {run.id: FixRequest.model_validate(run.request) for run in active}

    uncached_source_ids = {
        run.source_run_id
        for run in active
        if run.source_run_id is not None and not AgentFixRun.source_run.is_cached(run)
    }
    live_source_ids: set[UUID] = set()
    if uncached_source_ids:
        live_source_ids.update(
            HostedHarnessJob.no_workspace_objects.filter(
                id__in=uncached_source_ids, deleted=False
            ).values_list("id", flat=True)
        )
    for run in active:
        if (
            run.source_run_id is not None
            and AgentFixRun.source_run.is_cached(run)
            and run.source_run is not None
            and not run.source_run.deleted
        ):
            live_source_ids.add(run.source_run_id)

    sources_with_executions: set[UUID] = set()
    failing_keys_by_source: dict[UUID, set[str]] = defaultdict(set)
    if live_source_ids:
        for (
            job_id,
            scenario_key,
            call_metadata,
        ) in HostedHarnessExecution.no_workspace_objects.filter(
            job_id__in=live_source_ids
        ).values_list(
            "job_id",
            "source_scenario__scenario_key",
            "call_execution__call_metadata",
        ):
            sources_with_executions.add(job_id)
            receipt = graded_call_receipt(call_metadata)
            judged = judged_sub_goals(receipt) if isinstance(receipt, Mapping) else {}
            if any(held is False for held in judged.values()):
                failing_keys_by_source[job_id].add(scenario_key)

    writing = [run for run in active if run.suite_version_id is None]
    checking = [run for run in active if run.suite_version_id is not None]

    turn_by_run: dict[UUID, tuple[UUID, int, datetime]] = {}
    if writing:
        client_to_run = {f"fix-{run.id}-variations": run.id for run in writing}
        commands = list(
            HostedHarnessConversationMessage.no_workspace_objects.filter(
                conversation__job_id__in=[
                    run.environment_id
                    for run in writing
                    if run.environment_id is not None
                ],
                client_request_id__in=list(client_to_run),
            ).values("id", "conversation_id", "client_request_id")
        )
        if commands:
            conv_ids = {row["conversation_id"] for row in commands}
            cmd_id_strs = [str(row["id"]) for row in commands]
            starts: dict[tuple[UUID, str], tuple[int, datetime]] = {}
            for conv_id, seq, emitted_at, payload in (
                HostedHarnessConversationEvent.no_workspace_objects.filter(
                    conversation_id__in=conv_ids,
                    kind="turn_started",
                    payload__command_message_id__in=cmd_id_strs,
                )
                .order_by("sequence")
                .values_list("conversation_id", "sequence", "emitted_at", "payload")
            ):
                cmd_msg_id = str((payload or {}).get("command_message_id") or "")
                if cmd_msg_id:
                    starts[(conv_id, cmd_msg_id)] = (seq, emitted_at)
            for row in commands:
                client_id = row["client_request_id"]
                run_id = client_to_run.get(client_id) if client_id else None
                if run_id is None:
                    continue
                started = starts.get((row["conversation_id"], str(row["id"])))
                if started is not None:
                    turn_by_run[run_id] = (row["conversation_id"], *started)

    submitted_by_run: dict[UUID, int] = {}
    if turn_by_run:
        boundary_q = Q()
        for conv_id, start_seq, _ in turn_by_run.values():
            boundary_q |= Q(conversation_id=conv_id, sequence__gt=start_seq)
        boundaries = list(
            HostedHarnessConversationEvent.no_workspace_objects.filter(
                boundary_q,
                kind__in=("turn_started", "turn_completed", "turn_interrupted"),
            )
            .order_by("conversation_id", "sequence")
            .values_list("conversation_id", "sequence")
        )
        end_seq_by_run: dict[UUID, int | None] = {}
        for run_id, (conv_id, start_seq, _) in turn_by_run.items():
            end_seq_by_run[run_id] = next(
                (
                    seq
                    for b_conv, seq in boundaries
                    if b_conv == conv_id and seq > start_seq
                ),
                None,
            )
        tool_q = Q()
        for run_id, (conv_id, start_seq, _) in turn_by_run.items():
            span = Q(conversation_id=conv_id, sequence__gt=start_seq)
            if (end_seq := end_seq_by_run[run_id]) is not None:
                span &= Q(sequence__lt=end_seq)
            tool_q |= span
        submitted_events = list(
            HostedHarnessConversationEvent.no_workspace_objects.filter(
                tool_q,
                kind="tool_started",
                payload__tool="submit_scenario",
            ).values_list("conversation_id", "sequence")
        )
        for run_id, (conv_id, start_seq, _) in turn_by_run.items():
            end_seq = end_seq_by_run[run_id]
            submitted_by_run[run_id] = sum(
                1
                for e_conv, e_seq in submitted_events
                if e_conv == conv_id
                and e_seq > start_seq
                and (end_seq is None or e_seq < end_seq)
            )

    suite_versions_by_id: dict[UUID, HarnessSuiteVersion] = {}
    uncached_sv_ids = {
        run.suite_version_id
        for run in checking
        if run.suite_version_id is not None
        and not AgentFixRun.suite_version.is_cached(run)
    }
    if uncached_sv_ids:
        for suite_row in HarnessSuiteVersion.no_workspace_objects.filter(
            id__in=uncached_sv_ids
        ).only("id", "fix_run_id", "documents"):
            suite_versions_by_id[suite_row.id] = suite_row
    for run in checking:
        if (
            run.suite_version_id is not None
            and AgentFixRun.suite_version.is_cached(run)
            and run.suite_version is not None
        ):
            suite_versions_by_id[run.suite_version_id] = run.suite_version

    check_jobs: dict[UUID, HostedHarnessJob | None] = {}
    uncached_check_run_ids: list[UUID] = []
    for run in checking:
        prefetched: list[HostedHarnessJob] | None = getattr(run, "check_run_list", None)
        if prefetched is not None:
            check_jobs[run.id] = next(
                (r for r in reversed(prefetched) if r.fix_label == VARIATIONS_LABEL),
                None,
            )
        else:
            uncached_check_run_ids.append(run.id)
    if uncached_check_run_ids:
        for job in (
            HostedHarnessJob.no_workspace_objects.filter(
                fix_run_id__in=uncached_check_run_ids,
                fix_label=VARIATIONS_LABEL,
            )
            .only("id", "fix_run_id", "scenario_count")
            .order_by("-created_at")
        ):
            if job.fix_run_id is not None and job.fix_run_id not in check_jobs:
                check_jobs[job.fix_run_id] = job
    job_ids = [
        check_job.id for check_job in check_jobs.values() if check_job is not None
    ]
    checked_by_job: dict[UUID, int] = {}
    if job_ids:
        checked_by_job = dict(
            HostedHarnessExecution.no_workspace_objects.filter(
                job_id__in=job_ids,
                call_execution__status__in=_FINISHED_CHECK_CALL_STATUSES,
            )
            .values("job_id")
            .annotate(n=Count("id"))
            .values_list("job_id", "n")
        )

    out: dict[UUID, VariationsProgress | None] = {}
    for run in active:
        req = requests[run.id]
        orig_keys = [
            key for key in req.target_scenario_keys if key not in req.variation_parents
        ]
        if (
            run.source_run_id is not None
            and run.source_run_id in sources_with_executions
        ):
            failing_keys = failing_keys_by_source[run.source_run_id]
            failing_count = sum(1 for key in orig_keys if key in failing_keys)
        else:
            failing_count = len(orig_keys)
        target_count = failing_count * req.variations_per_case

        if run.suite_version_id is None:
            turn = turn_by_run.get(run.id)
            raw_submitted = submitted_by_run.get(run.id, 0)
            submitted_count = (
                min(raw_submitted, target_count) if target_count > 0 else raw_submitted
            )
            origin = turn[2] if turn is not None else (run.started_at or run.created_at)
            out[run.id] = VariationsProgress(
                phase="writing",
                target_count=target_count,
                submitted_count=submitted_count,
                written_count=0,
                checked_count=0,
                check_total=0,
                elapsed_seconds=max(0, int((now - origin).total_seconds())),
            )
            continue

        suite_ver = suite_versions_by_id.get(run.suite_version_id)
        written_count = len(written_variations(suite_ver))
        check_job = check_jobs.get(run.id)
        check_total = int(check_job.scenario_count) if check_job is not None else 0
        checked_count = (
            min(int(checked_by_job.get(check_job.id, 0)), check_total)
            if check_job is not None
            else 0
        )
        origin = run.started_at or run.created_at
        out[run.id] = VariationsProgress(
            phase="checking",
            target_count=target_count,
            submitted_count=0,
            written_count=written_count,
            checked_count=checked_count,
            check_total=check_total,
            elapsed_seconds=max(0, int((now - origin).total_seconds())),
        )
    return out


def variations_progress(
    fix_run: AgentFixRun,
    *,
    preloaded: Mapping[UUID, VariationsProgress | None] | None = None,
) -> VariationsProgress | None:
    """Live Step 1 variation progress for an active run on the variations step; None otherwise."""
    if (
        fix_run.step != FixStep.VARIATIONS.value
        or fix_run.state not in AgentFixRun.ACTIVE_STATES
    ):
        return None
    if preloaded is not None:
        return preloaded.get(fix_run.id)
    return preload_variations_progress([fix_run]).get(fix_run.id)


_MEDIAN_DURATION_CACHE_KEY = "agent_fix:median_duration_seconds"
_MEDIAN_DURATION_TTL_SECONDS = 300
_MEDIAN_MIN_SAMPLES = 5
_MEDIAN_SAMPLE_SIZE = 50
_COMPLETED_DURATION_STATES = (
    AgentFixRun.State.READY,
    AgentFixRun.State.NO_IMPROVEMENT,
    AgentFixRun.State.NOT_REPRODUCED,
    AgentFixRun.State.OUT_OF_BUDGET,
)


class QueuePosition(NamedTuple):
    """Fair-share queue rank and estimated wait for one queued Epoch."""

    position: int
    ahead: int
    reason: Literal["org_limit", "platform_capacity"]
    estimated_wait_seconds: int | None


def effective_org_max_running(organization_id: UUID | str) -> int:
    """Maximum concurrent engine-backed Epochs permitted for ``organization_id``."""
    from simulate.services.harness_usage import (
        effective_org_max_running as _effective_org_max_running,
    )

    return _effective_org_max_running(organization_id)


def fair_share_pick(
    running_by_org: Mapping[UUID, int],
    queued_rows: Sequence[tuple[UUID, UUID, datetime]],
    org_caps: Mapping[UUID, int],
    *,
    limit: int | None = None,
) -> tuple[list[UUID], dict[UUID, deque[UUID]]]:
    """Pick queued fix IDs in fair-share min-heap order across organizations.

    ``queued_rows`` must be ordered by ``(created_at, id)``. Returns
    ``(picked_ids, remaining_by_org)``.
    """
    if limit is not None and limit <= 0:
        remaining: dict[UUID, deque[UUID]] = defaultdict(deque)
        for fix_id, org_id, _created_at in queued_rows:
            remaining[org_id].append(fix_id)
        return [], remaining

    org_queues: dict[UUID, deque[tuple[UUID, datetime]]] = defaultdict(deque)
    for fix_id, org_id, created_at in queued_rows:
        org_queues[org_id].append((fix_id, created_at))

    sim_running: dict[UUID, int] = dict(running_by_org)
    heap: list[tuple[int, datetime, UUID, UUID]] = []
    for org_id, queue in org_queues.items():
        if sim_running.get(org_id, 0) < org_caps[org_id]:
            oldest_id, oldest_created_at = queue[0]
            heapq.heappush(
                heap, (sim_running.get(org_id, 0), oldest_created_at, oldest_id, org_id)
            )

    picked: list[UUID] = []
    while heap and (limit is None or len(picked) < limit):
        _running_count, _created_at, fix_id, org_id = heapq.heappop(heap)
        queue = org_queues[org_id]
        queue.popleft()
        picked.append(fix_id)
        sim_running[org_id] = sim_running.get(org_id, 0) + 1
        if queue and sim_running[org_id] < org_caps[org_id]:
            next_id, next_created_at = queue[0]
            heapq.heappush(
                heap, (sim_running[org_id], next_created_at, next_id, org_id)
            )

    remaining_by_org = {
        org_id: deque(item[0] for item in queue)
        for org_id, queue in org_queues.items()
        if queue
    }
    return picked, remaining_by_org


def _median_epoch_duration_seconds() -> float | None:
    """Cached median wall duration of recent completed Epochs, or None if too few."""
    try:
        cached = cache.get(_MEDIAN_DURATION_CACHE_KEY)
    except Exception:  # noqa: BLE001 - wait estimates fail open without cache
        logger.warning("agent_fix_median_duration_cache_get_failed", exc_info=True)
        cached = None
    if cached is not None:
        val = float(cached)
        return None if val <= 0 else val

    rows = (
        AgentFixRun.no_workspace_objects.filter(
            ENGINE_SLOT_Q,
            deleted=False,
            state__in=_COMPLETED_DURATION_STATES,
            started_at__isnull=False,
            finished_at__isnull=False,
        )
        .order_by("-finished_at", "-id")
        .values_list("started_at", "finished_at")[:_MEDIAN_SAMPLE_SIZE]
    )
    durations = [
        (finished_at - started_at).total_seconds()
        for started_at, finished_at in rows
        if started_at is not None
        and finished_at is not None
        and finished_at > started_at
    ]
    result = float(median(durations)) if len(durations) >= _MEDIAN_MIN_SAMPLES else None
    try:
        cache.set(
            _MEDIAN_DURATION_CACHE_KEY,
            result if result is not None else -1,
            _MEDIAN_DURATION_TTL_SECONDS,
        )
    except Exception:  # noqa: BLE001 - cache warming is fail-open
        logger.warning("agent_fix_median_duration_cache_set_failed", exc_info=True)
    return result


def _estimate_wait_seconds(
    position: int, concurrency: int, median_duration: float | None
) -> int | None:
    if median_duration is None or median_duration <= 0:
        return None
    slots = max(1, concurrency)
    return max(0, int(math.ceil(position / slots) * median_duration / 2))


def queue_positions_for_runs(
    fix_runs: Sequence[AgentFixRun],
) -> dict[UUID, QueuePosition]:
    """Compute fair-share queue positions for any queued runs in ``fix_runs``."""
    queued_targets = [run for run in fix_runs if run.state == AgentFixRun.State.QUEUED]
    if not queued_targets:
        return {}

    running_by_org: dict[UUID, int] = dict(
        AgentFixRun.no_workspace_objects.filter(
            ENGINE_SLOT_Q,
            deleted=False,
            state__in=(AgentFixRun.State.RUNNING, AgentFixRun.State.STOPPING),
        )
        .order_by()
        .values("organization_id")
        .annotate(n=Count("id"))
        .values_list("organization_id", "n")
    )
    queued_rows = list(
        AgentFixRun.no_workspace_objects.filter(
            ENGINE_SLOT_Q,
            deleted=False,
            state=AgentFixRun.State.QUEUED,
        )
        .order_by("created_at", "id")
        .values_list("id", "organization_id", "created_at")
    )
    if not queued_rows:
        return {}

    org_caps = {
        org_id: effective_org_max_running(org_id)
        for org_id in {row[1] for row in queued_rows}
    }
    org_fifo_index: dict[UUID, int] = {}
    org_counts: dict[UUID, int] = defaultdict(int)
    for fix_id, org_id, _created_at in queued_rows:
        org_fifo_index[fix_id] = org_counts[org_id]
        org_counts[org_id] += 1

    picked, remaining_by_org = fair_share_pick(
        running_by_org, queued_rows, org_caps, limit=None
    )
    target_ids = {run.id for run in queued_targets}
    total_running = sum(running_by_org.values())
    median_duration = _median_epoch_duration_seconds()

    positions: dict[UUID, QueuePosition] = {}
    for idx, fix_id in enumerate(picked):
        if fix_id not in target_ids:
            continue
        pos = idx + 1
        positions[fix_id] = QueuePosition(
            position=pos,
            ahead=idx,
            reason="platform_capacity",
            estimated_wait_seconds=_estimate_wait_seconds(
                pos, total_running, median_duration
            ),
        )
    for org_id, rem_queue in remaining_by_org.items():
        org_running = running_by_org.get(org_id, 0)
        for fix_id in rem_queue:
            if fix_id not in target_ids:
                continue
            org_idx = org_fifo_index[fix_id]
            pos = org_idx + 1
            positions[fix_id] = QueuePosition(
                position=pos,
                ahead=org_idx,
                reason="org_limit",
                estimated_wait_seconds=_estimate_wait_seconds(
                    pos, org_running, median_duration
                ),
            )
    return positions
