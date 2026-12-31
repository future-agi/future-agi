"""Reads for sandbox-free change verification: chain grouping, options, baseline/checked
version projections, must-pass summaries, and batched check-run cost reads."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, NamedTuple
from uuid import UUID

from django.conf import settings
from django.db.models import Exists, OuterRef, Prefetch, Q, QuerySet

from simulate.models import (
    AgentFixCandidate,
    AgentFixRun,
    AgentVersion,
    HarnessAgentVersionRuntime,
    HarnessSuiteMember,
    HostedHarnessExecution,
    HostedHarnessJob,
)
from simulate.pydantic_schemas.agent_fix import OUTSIDE_ATTEMPTS_MAX
from simulate.selectors.agent_fix import (
    FINISHED_RUN_STATES,
    VERIFY_CHANGE_Q,
    SplitHistory,
    active_fix_blocker,
    environment_split_history,
    held_back_keys,
    preload_variations_progress,
    queue_positions_for_runs,
    reusable_check_run_ids,
    run_number,
    scenario_results,
    split_seed,
    with_result_links,
    with_spend,
)
from simulate.selectors.agent_fix_outside import attempts_used, counts_as_attempt
from simulate.selectors.runs import user_runs
from simulate.services.harness_environment import environment_name
from simulate.services.harness_github import short_ref
from simulate.services.harness_verify import pick_held_back, preview_held_back
from simulate.services.harness_versioning.locked_versions import run_locked_version
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_ingestion import graded_call_receipt
from simulate.services.run_limit_unit import shown_credit_places
from simulate.services.run_reliability_v3 import majority_passed

OUTSIDE_CANDIDATE_Q = Q(request__outside_candidate__number__isnull=False)
VERIFY_MODE_Q = VERIFY_CHANGE_Q | OUTSIDE_CANDIDATE_Q

# Maximum baseline runs offered in the verify-options selector.
_BASELINE_RUNS_LIMIT = 50


class VerifySplit(NamedTuple):
    """Deterministic target, held-back, and must-pass scenario split for a baseline run."""

    total_count: int
    target_keys: list[str]
    held_back_keys: list[str]
    protected_keys: list[str]
    failing_sub_goals: list[str]
    locked_version_id: UUID | None
    # Every failing target still passed in most of its baseline trials: no change can
    # show a fix against this run.
    flaky_only: bool = False


def is_verify_change(fix_run: AgentFixRun) -> bool:
    """Whether ``fix_run`` verifies a user-selected agent version without a sandbox."""
    return bool((getattr(fix_run, "request", None) or {}).get("verify_change"))


def is_verify_mode(fix_run: AgentFixRun) -> bool:
    """Whether ``fix_run`` is a verification run (sandbox-free verify-change or coding-agent attempt)."""
    req = getattr(fix_run, "request", None) or {}
    return bool(req.get("verify_change") or req.get("outside_candidate"))


def verify_mode_runs(source_run: HostedHarnessJob) -> QuerySet[AgentFixRun]:
    """Every verify-change and outside-candidate run on ``source_run``, oldest first."""
    return AgentFixRun.no_workspace_objects.filter(
        VERIFY_MODE_Q,
        source_run=source_run,
    ).order_by("created_at", "id")


def usd_to_credits(amount: Decimal) -> float:
    """US dollars as the credits an answer shows, rounded for its caller's unit."""
    return round(float(amount), shown_credit_places())


def verify_chain(fix_run: AgentFixRun) -> list[AgentFixRun]:
    """For a verify/outside run on a baseline run, every verify/outside run on that
    same baseline ordered chronologically oldest-first, with spend annotations populated.
    Regular Epochs or runs without a source_run return ``[fix_run]``."""
    if not is_verify_mode(fix_run) or fix_run.source_run_id is None:
        return [fix_run]
    runs: list[AgentFixRun] = list(
        with_spend(
            AgentFixRun.no_workspace_objects.filter(
                VERIFY_MODE_Q,
                source_run_id=fix_run.source_run_id,
                environment_id=fix_run.environment_id,
            )
        )
        .select_related(
            "base_agent_version",
            "environment__agent_version__agent_definition",
            "environment__agent_version__harness_runtime",
            "closed_by",
        )
        .prefetch_related(
            "candidates__agent_version__harness_runtime",
            "candidates__override_by",
            Prefetch(
                "check_runs",
                queryset=_verify_check_runs_queryset(),
                to_attr="check_run_list",
            ),
        )
        .order_by("created_at", "id")
    )
    if all(one.id != fix_run.id for one in runs):
        runs.append(fix_run)
        runs.sort(key=lambda r: (r.created_at, str(r.id)))
    return runs


def used_verify_runs(source_run: HostedHarnessJob) -> list[AgentFixRun]:
    """Every verify-change and outside-candidate run on ``source_run`` that counts
    toward the attempt cap (not an unchecked ending, or already has a candidate verdict)."""
    return [
        run
        for run in verify_mode_runs(source_run).prefetch_related("candidates")
        if counts_as_attempt(run)
    ]


def collapse_verify_chains(queryset: QuerySet[AgentFixRun]) -> QuerySet[AgentFixRun]:
    """Hide superseded earlier runs in a verify/outside chain on the same baseline run,
    keeping the latest matching run per baseline while leaving every regular Epoch untouched."""
    newer = (
        queryset.order_by()
        .filter(
            VERIFY_MODE_Q,
            environment_id=OuterRef("environment_id"),
            source_run_id=OuterRef("source_run_id"),
        )
        .filter(
            Q(created_at__gt=OuterRef("created_at"))
            | Q(created_at=OuterRef("created_at"), id__gt=OuterRef("id"))
        )
    )
    superseded = VERIFY_MODE_Q & Q(source_run_id__isnull=False) & Exists(newer)
    return queryset.exclude(superseded)


def aggregated_verify_candidates(
    fix_run: AgentFixRun,
    *,
    chain: Sequence[AgentFixRun] | None = None,
) -> list[AgentFixCandidate]:
    """Candidates rendered for ``fix_run``. For verify/outside runs, gathers every
    candidate across the baseline's verify chain oldest-first, annotating non-persisted
    ``_chain_attempt`` (1..N) and ``_chain_fix_run`` so the serializer numbers them
    sequentially and pulls each candidate's check runs from its own run."""
    if not is_verify_mode(fix_run):
        return list(fix_run.candidates.all())
    runs = list(chain) if chain is not None else verify_chain(fix_run)
    gathered: list[AgentFixCandidate] = []
    attempt_number = 0
    for run in runs:
        for candidate in run.candidates.all():
            attempt_number += 1
            candidate.fix_run = run
            candidate._chain_attempt = attempt_number  # type: ignore[attr-defined]
            candidate._chain_fix_run = run  # type: ignore[attr-defined]
            gathered.append(candidate)
    return gathered


def _version_label(version: AgentVersion | None) -> str | None:
    if version is None:
        return None
    if version.version_name:
        return version.version_name
    return f"v{version.version_number}"


def _version_ref(version: AgentVersion | None) -> str | None:
    if version is None:
        return None
    try:
        runtime = version.harness_runtime
    except HarnessAgentVersionRuntime.DoesNotExist:
        runtime = None
    if (
        runtime is None
        or runtime.source_kind != HarnessAgentVersionRuntime.SourceKind.GITHUB
    ):
        return None
    source = runtime.source if isinstance(runtime.source, Mapping) else {}
    branch = short_ref(source.get("ref")) or "default branch"
    commit = str(source.get("commit_sha") or "")[:7]
    return f"{branch} @ {commit}" if commit else branch


def verify_baseline_view(
    fix_run: AgentFixRun,
    *,
    source_run_links: Mapping[UUID, UUID | None] | None = None,
) -> dict[str, Any] | None:
    """Baseline run identity for ``AgentFixRunSerializer.baseline_run``."""
    execution_id = getattr(fix_run, "source_execution_id", None)
    run_test_id: UUID | None = None
    source_run_id = fix_run.source_run_id
    if (
        source_run_links is not None
        and source_run_id is not None
        and source_run_id in source_run_links
    ):
        run_test_id = source_run_links[source_run_id]
    if (
        (execution_id is None or run_test_id is None)
        and fix_run.source_run_id
        and fix_run.source_run
    ):
        source = fix_run.source_run
        if not source.deleted:
            if execution_id is None and source.test_execution_id:
                execution_id = source.test_execution_id
            if run_test_id is None and source.run_test_id:
                run_test_id = source.run_test_id
    if execution_id is None:
        return None
    base = fix_run.base_agent_version
    return {
        "id": execution_id,
        "run_id": run_test_id,
        "number": getattr(fix_run, "source_run_number", None),
        "agent_version_id": (
            base.id if base is not None else fix_run.base_agent_version_id
        ),
        "agent_version_label": _version_label(base),
        "agent_version_number": base.version_number if base is not None else None,
    }


def checked_version_view(
    fix_run: AgentFixRun,
    *,
    candidates: Sequence[AgentFixCandidate] | None = None,
) -> dict[str, Any] | None:
    """Latest candidate's agent version for verify-mode runs; ``None`` for regular Epochs."""
    if not is_verify_mode(fix_run):
        return None
    items = (
        list(candidates) if candidates is not None else list(fix_run.candidates.all())
    )
    if not items:
        return None
    version = items[-1].agent_version
    return {
        "id": version.id,
        "version_number": version.version_number,
        "label": _version_label(version),
        "ref": _version_ref(version),
    }


def _prior_verify_held_back_keys(source_run: HostedHarnessJob) -> list[str] | None:
    """Held-back scenario keys recorded on the first verify-change run for ``source_run``.

    Returns ``None`` when no prior verify-change run exists for ``source_run``.
    """
    source_run_id = getattr(source_run, "id", None)
    if source_run_id is None:
        return None
    prior_request = (
        AgentFixRun.no_workspace_objects.filter(
            VERIFY_CHANGE_Q,
            source_run_id=source_run_id,
        )
        .order_by("created_at", "id")
        .values_list("request", flat=True)
        .first()
    )
    if not isinstance(prior_request, Mapping):
        return None
    raw_keys = prior_request.get("held_back_scenario_keys")
    if not isinstance(raw_keys, list):
        return None
    return [str(key) for key in raw_keys if isinstance(key, str) and key]


def compute_verify_split(source_run: HostedHarnessJob) -> VerifySplit:
    """Compute target, held-back, and must-pass scenario keys for ``source_run``.

    Locked versions use their test split. Unlocked runs first reuse the held-back
    keys recorded on the earliest verify-change run for ``source_run`` so repeated
    verify attempts on the same baseline stay deterministic even if an Epoch later
    searches a case. Otherwise, unlocked runs intersect ``preview_held_back`` with
    ``target_keys`` while excluding coding-agent ``seen_keys``/``read_keys`` and
    Epoch-searched keys, filtering to majority-passing baseline cases before falling
    back to environment-seeded ``held_back_keys`` / ``pick_held_back`` (which also
    exclude ``seen_keys``, ``read_keys``, and Epoch-searched keys). A held-back case
    the baseline failed in most of its trials is checked as a plain target instead:
    with nothing to hold, it could never fail the held-back check.
    """
    ran = scenario_results(source_run)
    in_most_trials = {r.key: majority_passed(r.trial_outcomes) for r in ran}
    failing_by_scenario = {
        r.key: r.failing_sub_goals for r in ran if r.failing_sub_goals
    }
    target_keys = (
        list(failing_by_scenario) if failing_by_scenario else [r.key for r in ran]
    )
    target_set = frozenset(target_keys)
    failing_sub_goals = list(
        dict.fromkeys(goal for goals in failing_by_scenario.values() for goal in goals)
    ) or ["regression_check"]
    locked_version = run_locked_version(source_run)
    if not failing_by_scenario:
        # A 100%-passing baseline has no failing targets to hold back; every scenario
        # runs as a regression-check target so target and protected sets stay disjoint.
        held_back: list[str] = []
    elif locked_version is not None:
        held_back = [
            key
            for key in held_back_keys(
                source_run,
                failing_by_scenario,
                locked_version,
            )
            if in_most_trials.get(key) is True
        ]
    elif not any(in_most_trials.get(key) is True for key in target_keys):
        # No target scenario passed a majority of baseline trials, so none can be
        # held back; skip prior-run and environment history lookups.
        held_back = []
    else:
        prior_held_back = _prior_verify_held_back_keys(source_run)
        if prior_held_back is not None:
            held_back = [
                key
                for key in prior_held_back
                if key in target_set and in_most_trials.get(key) is True
            ]
        else:
            environment = getattr(source_run, "environment", None)
            environment_id = getattr(source_run, "environment_id", None)
            history = (
                environment_split_history(environment_id)
                if environment_id is not None
                else SplitHistory(held=frozenset(), searched=frozenset())
            )
            chosen = preview_held_back(environment) if environment is not None else None
            chosen_seen: frozenset[str] = (
                frozenset(chosen.seen_keys) | frozenset(chosen.read_keys)
                if chosen is not None
                else frozenset()
            )
            excluded_keys = frozenset(history.searched) | chosen_seen
            held_back = []
            if chosen is not None:
                chosen_held = frozenset(chosen.scenario_keys)
                held_back = [
                    key
                    for key in target_keys
                    if key in chosen_held
                    and key not in excluded_keys
                    and in_most_trials.get(key) is True
                ]
            if not held_back:
                unseen_failing = (
                    {
                        key: goals
                        for key, goals in failing_by_scenario.items()
                        if key not in chosen_seen
                    }
                    if chosen_seen
                    else failing_by_scenario
                )
                fallback_history = (
                    SplitHistory(
                        held=frozenset(history.carried) - chosen_seen,
                        searched=excluded_keys,
                    )
                    if chosen_seen
                    else history
                )
                fallback_held = (
                    held_back_keys(
                        source_run,
                        unseen_failing,
                        None,
                        history=fallback_history,
                    )
                    if len(unseen_failing) >= settings.AGENT_FIX_MIN_FAILING_CASES
                    else []
                )
                held_back = [
                    key
                    for key in fallback_held
                    if key not in excluded_keys and in_most_trials.get(key) is True
                ]
                if not held_back:
                    unsearched = [
                        key
                        for key in target_keys
                        if key not in excluded_keys and in_most_trials.get(key) is True
                    ]
                    if len(unsearched) >= 3:
                        held_back = [
                            key
                            for key in pick_held_back(
                                split_seed(source_run), unsearched
                            )
                            if key not in excluded_keys
                            and in_most_trials.get(key) is True
                        ]
    held_set = set(held_back)
    locked_test = (
        locked_version.test_keys if locked_version is not None else frozenset()
    )
    # Must-pass reads the gate's rule: a case the baseline passed in most of its trials,
    # and not already in the target or held-back set.
    protected_keys = [
        r.key
        for r in ran
        if in_most_trials.get(r.key) is True
        and r.key not in target_set
        and r.key not in held_set
        and r.key not in locked_test
    ]
    return VerifySplit(
        total_count=len(ran),
        target_keys=target_keys,
        held_back_keys=held_back,
        protected_keys=protected_keys,
        failing_sub_goals=failing_sub_goals,
        locked_version_id=locked_version.id if locked_version is not None else None,
        flaky_only=bool(failing_by_scenario)
        and all(in_most_trials.get(key) is True for key in target_keys),
    )


def dominant_unjudged_failure(
    run: HostedHarnessJob,
    scenario_keys: Sequence[str],
) -> tuple[str, int] | None:
    """Most common non-agent receipt failure code across ``scenario_keys`` in ``run``
    as ``(code, count)``, or ``None`` when no non-agent failure code was recorded."""
    keys = list(dict.fromkeys(scenario_keys))
    if not keys:
        return None
    counts: Counter[str] = Counter()
    metadatas = HostedHarnessExecution.no_workspace_objects.filter(
        job=run,
        source_scenario__scenario_key__in=keys,
    ).values_list("call_execution__call_metadata", flat=True)
    for metadata in metadatas:
        receipt = graded_call_receipt(metadata)
        if not isinstance(receipt, Mapping):
            continue
        failure = receipt.get("failure")
        if not isinstance(failure, Mapping) or failure.get("domain") == "agent":
            continue
        code = str(failure.get("code") or "").strip()
        if code:
            counts[code] += 1
    if not counts:
        return None
    return min(counts.items(), key=lambda item: (-item[1], item[0]))


def _agent_definition_id(environment: HostedHarnessJob) -> UUID | None:
    if environment.agent_version_id and environment.agent_version is not None:
        return environment.agent_version.agent_definition_id
    if environment.run_test_id and environment.run_test is not None:
        return environment.run_test.agent_definition_id
    return None


def verify_options(
    environment: HostedHarnessJob,
    *,
    source_run: HostedHarnessJob | None = None,
    held_back_visible: bool = True,
) -> dict[str, Any]:
    """Selectable agent versions, finished user baseline runs, scenario split counts,
    and any blocker for verifying a change on ``environment``."""
    if source_run is not None and source_run.state not in FINISHED_RUN_STATES:
        raise HostedHarnessError(
            "fix_source_running",
            "This run is still going. Verify a change once it finishes.",
            status_code=409,
        )
    definition_id = _agent_definition_id(environment)
    versions: list[AgentVersion] = []
    if definition_id is not None:
        versions = list(
            AgentVersion.no_workspace_objects.filter(
                Q(workspace_id=environment.workspace_id) | Q(workspace__isnull=True),
                agent_definition_id=definition_id,
                organization_id=environment.organization_id,
                deleted=False,
            )
            .exclude(
                harness_runtime__preflight_status=HarnessAgentVersionRuntime.PreflightStatus.DISCARDED
            )
            .select_related("harness_runtime")
            .order_by("-version_number", "-created_at")
        )
    baseline_runs_qs = (
        HostedHarnessJob.no_workspace_objects.filter(
            user_runs(),
            environment=environment,
            state__in=FINISHED_RUN_STATES,
            deleted=False,
            test_execution__isnull=False,
            test_execution__deleted=False,
        )
        .select_related("agent_version")
        .annotate(number=run_number())
        .order_by("-terminal_at", "-created_at")
    )
    baseline_objs = list(baseline_runs_qs[:_BASELINE_RUNS_LIMIT])
    if source_run is not None and all(one.id != source_run.id for one in baseline_objs):
        annotated = baseline_runs_qs.filter(id=source_run.id).first()
        if annotated is not None:
            baseline_objs.insert(0, annotated)

    selected_run = source_run or (baseline_objs[0] if baseline_objs else None)
    counts: dict[str, int] | None = None
    used = 0
    if selected_run is not None:
        if held_back_visible:
            split = compute_verify_split(selected_run)
            counts = {
                "total": split.total_count,
                "held_back": len(split.held_back_keys),
                "must_pass": len(split.protected_keys),
            }
        used = len(used_verify_runs(selected_run))

    blocked: dict[str, str] | None = None
    if environment.deleted or environment.state != HostedHarnessJob.State.COMPLETED:
        blocked = {
            "code": "environment_not_ready",
            "message": "This environment must finish building before you can verify a change.",
        }
    elif active := active_fix_blocker(environment):
        blocked = {"code": active.code, "message": active.message}
    elif not baseline_objs:
        blocked = {
            "code": "fix_verify_no_baseline",
            "message": "Run the environment at least once before verifying a change.",
        }
    elif len(versions) < 2:
        blocked = {
            "code": "fix_verify_needs_version",
            "message": "Create or sync another agent version before verifying a change.",
        }
    elif selected_run is not None and (refused := attempts_used(used)):
        blocked = {"code": refused.code, "message": refused.message}

    return {
        "environment": {
            "id": environment.id,
            "name": environment_name(environment),
            "version": (
                environment.environment_version.version_number
                if environment.environment_version_id
                and environment.environment_version
                else None
            ),
        },
        "agent_versions": [
            {
                "id": version.id,
                "version_number": version.version_number,
                "label": _version_label(version)
                or (
                    f"v{version.version_number}"
                    if version.version_number is not None
                    else "Version"
                ),
                "ref": _version_ref(version),
                "is_default": version.id == environment.agent_version_id,
                "created_at": version.created_at,
            }
            for version in versions
        ],
        "baseline_runs": [
            {
                "id": run.test_execution_id,
                "number": getattr(run, "number", None),
                "agent_version_id": run.agent_version_id
                or environment.agent_version_id,
                "agent_version_label": _version_label(
                    run.agent_version or environment.agent_version
                ),
                "finished_at": run.terminal_at,
                "scenario_count": run.scenario_count,
                "failed_count": run.failed_count,
            }
            for run in baseline_objs
        ],
        "selected_run_id": selected_run.test_execution_id if selected_run else None,
        "counts": counts,
        "attempts": {"used": used, "max": OUTSIDE_ATTEMPTS_MAX},
        "blocked": blocked,
    }


def must_pass_summary(
    source_run: HostedHarnessJob, suggested_protected: Sequence[str]
) -> dict[str, int]:
    """Total must-pass scenarios in the suite and how many passing baseline scenarios
    are re-run with each candidate."""
    env = source_run.environment if source_run.environment_id else None
    suite_version_id = source_run.suite_version_id or (
        env.suite_version_id if env is not None else None
    )
    explicit_count = 0
    if suite_version_id is not None:
        explicit_count = HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=suite_version_id,
            content__must_pass=True,
        ).count()
    rerun = len(suggested_protected)
    return {
        "total": max(explicit_count, rerun),
        "rerun_with_candidate": rerun,
    }


def check_run_cost_credits(
    run: HostedHarnessJob,
    *,
    costs: Mapping[Any, tuple[Decimal | None, Decimal | None]] | None = None,
) -> float | None:
    """A check run's billed cost in credits (``fix_cost_usd + fix_eval_cost_usd``), or
    ``None`` when no cost has been recorded yet."""
    if costs is not None and run.id in costs:
        fix_cost, eval_cost = costs[run.id]
    else:
        fix_cost = run.fix_cost_usd
        eval_cost = run.fix_eval_cost_usd
    if fix_cost is None and not eval_cost:
        return None
    total = (fix_cost or Decimal(0)) + (eval_cost or Decimal(0))
    return usd_to_credits(total)


def _verify_check_runs_queryset() -> QuerySet[HostedHarnessJob]:
    return with_result_links(
        HostedHarnessJob.no_workspace_objects.only(
            "id",
            "fix_run_id",
            "fix_label",
            "state",
            "run_test_id",
            "test_execution_id",
            "agent_version_id",
            "fix_cost_usd",
            "fix_eval_cost_usd",
            "created_at",
            "terminal_at",
        ).order_by("created_at")
    )


def preload_epoch_context(fix_runs: Sequence[AgentFixRun]) -> dict[str, Any]:
    """Batch-load verify chains and check-run costs for a page or single Epoch read so
    serialization runs with bounded queries and zero N+1s."""
    verify_chains: dict[UUID, list[AgentFixRun]] = {}
    check_run_costs: dict[Any, tuple[Decimal | None, Decimal | None]] = {}

    verify_runs = [
        run for run in fix_runs if is_verify_mode(run) and run.source_run_id is not None
    ]
    if verify_runs:
        source_ids = {run.source_run_id for run in verify_runs}
        env_ids = {run.environment_id for run in verify_runs}
        chain_rows = list(
            with_spend(
                AgentFixRun.no_workspace_objects.filter(
                    VERIFY_MODE_Q,
                    source_run_id__in=source_ids,
                    environment_id__in=env_ids,
                )
            )
            .select_related(
                "base_agent_version",
                "environment__agent_version__agent_definition",
                "environment__agent_version__harness_runtime",
                "closed_by",
            )
            .prefetch_related(
                "candidates__agent_version__harness_runtime",
                "candidates__override_by",
                Prefetch(
                    "check_runs",
                    queryset=_verify_check_runs_queryset(),
                    to_attr="check_run_list",
                ),
            )
            .order_by("created_at", "id")
        )
        by_group: dict[tuple[UUID, UUID | None], list[AgentFixRun]] = {}
        for row in chain_rows:
            by_group.setdefault((row.environment_id, row.source_run_id), []).append(row)
            for check_run in getattr(row, "check_run_list", ()):
                check_run_costs[check_run.id] = (
                    check_run.fix_cost_usd,
                    check_run.fix_eval_cost_usd,
                )
        for run in verify_runs:
            group = list(by_group.get((run.environment_id, run.source_run_id), []))
            if all(one.id != run.id for one in group):
                group.append(run)
                group.sort(key=lambda r: (r.created_at, str(r.id)))
            verify_chains[run.id] = group

    source_run_ids = {
        run.source_run_id for run in fix_runs if run.source_run_id is not None
    }
    source_run_links: dict[UUID, UUID | None] = {}
    if source_run_ids:
        for job_id, run_test_id in HostedHarnessJob.no_workspace_objects.filter(
            id__in=source_run_ids, deleted=False
        ).values_list("id", "run_test_id"):
            source_run_links[job_id] = run_test_id

    deferred_ids: list[Any] = []
    for run in fix_runs:
        for check_run in getattr(run, "check_run_list", ()):
            if check_run.id in check_run_costs:
                continue
            deferred = check_run.get_deferred_fields()
            if "fix_cost_usd" in deferred or "fix_eval_cost_usd" in deferred:
                deferred_ids.append(check_run.id)
            else:
                check_run_costs[check_run.id] = (
                    check_run.fix_cost_usd,
                    check_run.fix_eval_cost_usd,
                )
    if deferred_ids:
        for run_id, fix_cost, eval_cost in HostedHarnessJob.no_workspace_objects.filter(
            id__in=deferred_ids
        ).values_list("id", "fix_cost_usd", "fix_eval_cost_usd"):
            check_run_costs[run_id] = (fix_cost, eval_cost)

    lineage_spent_by_run: dict[UUID, Decimal] = {}
    spend_by_id: dict[UUID, Decimal] = {}
    parent_by_id: dict[UUID, UUID | None] = {}
    frontier: set[UUID] = set()
    for run in fix_runs:
        own = getattr(run, "fix_spent_usd", None)
        own_val = Decimal(own) if own is not None else Decimal(run.spent_usd or 0)
        spend_by_id[run.id] = own_val
        parent = run.retried_from_id or run.attempt_of_id
        parent_by_id[run.id] = parent
        if parent is None:
            lineage_spent_by_run[run.id] = own_val
        else:
            frontier.add(parent)

    missing_ancestors: set[UUID] = set()
    visited: set[UUID] = {run.id for run in fix_runs}
    while frontier:
        to_fetch = frontier - visited
        if not to_fetch:
            break
        visited |= to_fetch
        missing_ancestors |= to_fetch
        next_frontier: set[UUID] = set()
        for (
            anc_id,
            retried_from_id,
            attempt_of_id,
        ) in AgentFixRun.no_workspace_objects.filter(id__in=to_fetch).values_list(
            "id", "retried_from_id", "attempt_of_id"
        ):
            parent = retried_from_id or attempt_of_id
            parent_by_id[anc_id] = parent
            if parent is not None and parent not in visited:
                next_frontier.add(parent)
        frontier = next_frontier

    if missing_ancestors:
        for anc in with_spend(
            AgentFixRun.no_workspace_objects.filter(id__in=missing_ancestors).only(
                "id", "spent_usd"
            )
        ):
            spend_by_id[anc.id] = Decimal(getattr(anc, "fix_spent_usd", None) or 0)

    for run in fix_runs:
        if run.id in lineage_spent_by_run:
            continue
        total = Decimal(0)
        cursor: UUID | None = run.id
        seen_chain: set[UUID] = set()
        while cursor is not None and cursor not in seen_chain:
            seen_chain.add(cursor)
            total += spend_by_id.get(cursor, Decimal(0))
            cursor = parent_by_id.get(cursor)
        lineage_spent_by_run[run.id] = total

    earlier_by_run: dict[UUID, list[UUID]] = {}
    all_earlier_ids: set[UUID] = set()
    base_version_ids: set[Any] = set()
    for run in fix_runs:
        if not hasattr(run, "check_run_list"):
            continue
        earlier: list[UUID] = []
        seen_ancestors: set[UUID] = {run.id}
        anc_cursor: UUID | None = parent_by_id.get(run.id)
        while anc_cursor is not None and anc_cursor not in seen_ancestors:
            seen_ancestors.add(anc_cursor)
            earlier.append(anc_cursor)
            anc_cursor = parent_by_id.get(anc_cursor)
        earlier_by_run[run.id] = earlier
        if earlier and run.base_agent_version_id is not None:
            all_earlier_ids.update(earlier)
            base_version_ids.add(run.base_agent_version_id)

    earlier_runs_by_key: dict[tuple[UUID, Any], list[HostedHarnessJob]] = {}
    if all_earlier_ids and base_version_ids:
        for job in with_result_links(
            HostedHarnessJob.no_workspace_objects.filter(
                fix_run_id__in=all_earlier_ids,
                agent_version_id__in=base_version_ids,
                state=HostedHarnessJob.State.COMPLETED,
                deleted=False,
            )
        ).order_by("-created_at"):
            if job.fix_run_id is not None:
                earlier_runs_by_key.setdefault(
                    (job.fix_run_id, job.agent_version_id), []
                ).append(job)
                if job.id not in check_run_costs:
                    check_run_costs[job.id] = (
                        job.fix_cost_usd,
                        job.fix_eval_cost_usd,
                    )

    base_check_runs_by_run: dict[UUID, list[HostedHarnessJob]] = {}
    candidates_by_run: dict[UUID, list[HostedHarnessJob]] = {}
    candidate_ids: set[Any] = set()
    for run in fix_runs:
        if run.id not in earlier_by_run:
            continue
        base = run.base_agent_version_id
        own = [
            job
            for job in getattr(run, "check_run_list", ())
            if job.agent_version_id == base
        ]
        base_check_runs_by_run[run.id] = own
        earlier = earlier_by_run[run.id]
        if not earlier or base is None:
            continue
        labels = {job.fix_label for job in own}
        found = [
            job
            for anc_id in earlier
            for job in earlier_runs_by_key.get((anc_id, base), ())
            if job.fix_label not in labels
        ]
        found.sort(key=lambda job: job.created_at, reverse=True)
        if found:
            candidates_by_run[run.id] = found
            candidate_ids.update(job.id for job in found)

    usable_earlier = reusable_check_run_ids(candidate_ids) if candidate_ids else set()
    for run_id, found in candidates_by_run.items():
        own = base_check_runs_by_run[run_id]
        labels = {job.fix_label for job in own}
        for job in found:
            if job.id in usable_earlier and job.fix_label not in labels:
                labels.add(job.fix_label)
                own.append(job)

    return {
        "verify_chains": verify_chains,
        "check_run_costs": check_run_costs,
        "source_run_links": source_run_links,
        "lineage_spent_by_run": lineage_spent_by_run,
        "variations_progress_by_run": preload_variations_progress(fix_runs),
        "queue_positions": queue_positions_for_runs(fix_runs),
        "base_check_runs_by_run": base_check_runs_by_run,
    }
