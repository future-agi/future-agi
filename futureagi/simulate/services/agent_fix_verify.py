"""Sandbox-free change verification: run a user-selected agent version (code or hosted)
against a finished baseline run's failing, held-back, and must-pass scenarios."""

from __future__ import annotations

import math
import os
import re
import statistics
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import structlog
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from simulate.models import (
    AgentFixCandidate,
    AgentFixRun,
    AgentVersion,
    HarnessAgentVersionRuntime,
    HostedHarnessExecution,
    HostedHarnessJob,
)
from simulate.pydantic_schemas.agent_fix import (
    ALLOWED_MODELS_MAX,
    BUDGET_CREDITS_MAX,
    OUTSIDE_ATTEMPTS_MAX,
    OUTSIDE_SUMMARY_MAX,
    SCENARIOS_MAX,
    CandidateOutcome,
    CandidateVerdict,
    CeilingNumbers,
    FixRequest,
    FixStep,
    LaunchScenario,
    RecheckSpec,
    Surface,
    VerdictTier,
    VerdictTierPart,
    VerifyChangeSpec,
    model_key,
)
from simulate.selectors.agent_fix import (
    FINISHED_RUN_STATES,
    _read_usage,
    _reply_latencies,
    active_fix_blocker,
    agent_moved_on,
    default_max_minutes,
    fix_winner,
    is_outside_attempt,
    models_called,
    recheck_required_keys,
    reusable_recheck_baseline,
    scenario_results,
    source_run_usage,
)
from simulate.selectors.agent_fix_outside import attempts_used
from simulate.selectors.agent_fix_verify import (
    compute_verify_split,
    dominant_unjudged_failure,
    used_verify_runs,
    verify_mode_runs,
)
from simulate.selectors.evidence_import import evidence_origins
from simulate.services.agent_epoch_constraints import read_epoch_constraints
from simulate.services.agent_fix_agents import agent_kind
from simulate.services.agent_fix_engine import (
    ArchiveTree,
    archive_tree,
    candidate_patch,
    counted_files,
    store_candidate_patch,
    verified_candidate_patch,
)
from simulate.services.agent_fix_notify import (
    dedupe_notify_user_ids,
    notify_fix_run_completed,
)
from simulate.services.agent_fix_runs import (
    close_fix_run,
    enforce_org_epoch_admission,
)
from simulate.services.agent_reading_sandbox import version_source
from simulate.services.harness_agent_versions import advisory_xact_lock
from simulate.services.harness_evals import runnable_eval_config_ids
from simulate.services.harness_usage import require_harness_call_usage
from simulate.services.hosted_harness import (
    HostedHarnessError,
    VersionPicks,
    create_selected_harness_run,
    fail_unscheduled_run,
    max_executions_per_run,
)
from simulate.services.hosted_harness_gateway import acquire_source_archive
from simulate.services.hosted_harness_ingress import public_base_url
from simulate.services.run_reliability_v3 import majority_passed
from simulate.services.run_traces_v3 import CallUsage
from simulate.temporal.client import (
    start_agent_fix_verify_workflow,
    start_hosted_harness_gateway_workflow,
)
from simulate.utils.websocket_notifications import schedule_epoch_update
from tracer.services.trajectdb import TrajectDbError

logger = structlog.get_logger(__name__)

VERIFY_CHECK_LABEL = "verify-candidate"
RECHECK_BASELINE_LABEL = "recheck-baseline"
RECHECK_CANDIDATE_LABEL = "recheck-candidate"
# Trials a verification check run makes of each scenario. A scenario counts as passed only
# when it passes in most of its trials, on the baseline run and on the candidate alike.
VERIFY_TRIALS = 3
# One-sided exact test bar for target improvement over multi-trial baseline noise.
VERIFY_SCREEN_P = 0.30
# Minimum fraction of evaluated target and held-back scenarios that must produce a verdict
# (passed=True/False) before scoring a verification run; below this, simulator/infra
# errors close as FAILED (fix_verify_unjudged) instead of NO_IMPROVEMENT.
MIN_VALID_SHARE = 0.75

_CONFLICT_PATTERNS = (
    re.compile(r"^error:\s+patch failed:\s+(.+?):\d+\s*$"),
    re.compile(
        r"^error:\s+(.+?):\s+(?:patch does not apply|already exists|No such file|does not exist)"
    ),
)


def _version_already_checked(
    counted: Sequence[AgentFixRun], candidate_version_id: UUID
) -> bool:
    for run in counted:
        for candidate in run.candidates.all():
            if (
                candidate.agent_version_id == candidate_version_id
                and candidate.verdict is not None
            ):
                return True
    return False


def _source_run_trials(
    source_run: HostedHarnessJob | None,
    base_rows: Sequence[LaunchScenario] | None = None,
) -> int:
    """Repeat count observed on ``source_run``, or 0 when unavailable."""
    observed = max((len(row.trial_outcomes) for row in base_rows or ()), default=0)
    if observed > 0:
        return observed
    if source_run is None:
        return 0
    payload = source_run.payload if isinstance(source_run.payload, Mapping) else {}
    raw = payload.get("trials")
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw
    return 0


def _verify_trials(
    environment: HostedHarnessJob,
    source_run: HostedHarnessJob | None = None,
    *,
    base_rows: Sequence[LaunchScenario] | None = None,
) -> int:
    """Trials per scenario for a verification check run on ``environment``: a locked public
    benchmark refuses any count but its frozen repeats; otherwise match the source run's
    repeat count with a floor of ``VERIFY_TRIALS``."""
    from simulate.services.public_benchmarks import (
        benchmark_release_metadata,
        enforce_benchmark_run_repeats,
    )

    if benchmark_release_metadata(environment) is not None:
        return enforce_benchmark_run_repeats(environment, None)
    return max(VERIFY_TRIALS, _source_run_trials(source_run, base_rows))


def _repeat_pass_rates(
    keys: Sequence[str], results_by_key: Mapping[str, LaunchScenario]
) -> list[float]:
    """Per-repeat pass rate over ``keys`` across judged trial outcomes."""
    rows = [results_by_key[key] for key in keys if key in results_by_key]
    max_trials = max((len(row.trial_outcomes) for row in rows), default=0)
    rates: list[float] = []
    for trial_idx in range(max_trials):
        outcomes = [
            row.trial_outcomes[trial_idx]
            for row in rows
            if trial_idx < len(row.trial_outcomes)
            and row.trial_outcomes[trial_idx] in ("passed", "failed")
        ]
        if outcomes:
            passed = sum(1 for item in outcomes if item == "passed")
            rates.append(passed / len(outcomes))
    return rates


def _baseline_spread_pts(
    keys: Sequence[str], results_by_key: Mapping[str, LaunchScenario]
) -> int:
    """How far the baseline's pass rate moved between repeats, in percentage points."""
    rates = _repeat_pass_rates(keys, results_by_key)
    if len(rates) < 2:
        return 0
    return round((max(rates) - min(rates)) * 100)


def _convolve(a: Sequence[float], b: Sequence[float]) -> list[float]:
    out = [0.0] * (len(a) + len(b) - 1)
    for i, x in enumerate(a):
        for j, y in enumerate(b):
            out[i + j] += x * y
    return out


def _exact_improvement_p(
    keys: Sequence[str],
    base_by_key: Mapping[str, LaunchScenario],
    cand_by_key: Mapping[str, LaunchScenario],
) -> tuple[float, int, int, int, int]:
    """Stratified exact hypergeometric test comparing candidate vs baseline trials.

    Returns ``(p_value, cand_passed, cand_runs, base_passed, base_runs)``.
    """
    chance: list[float] = [1.0]
    cand_passed = cand_runs = base_passed = base_runs = 0
    for key in keys:
        base_row = base_by_key.get(key)
        cand_row = cand_by_key.get(key)
        base_judged = (
            [o for o in base_row.trial_outcomes if o in ("passed", "failed")]
            if base_row is not None
            else []
        )
        cand_judged = (
            [o for o in cand_row.trial_outcomes if o in ("passed", "failed")]
            if cand_row is not None
            else []
        )
        m = len(base_judged)
        k = len(cand_judged)
        if m == 0 or k == 0:
            continue
        x = sum(1 for o in cand_judged if o == "passed")
        b = sum(1 for o in base_judged if o == "passed")
        s = x + b
        n = k + m
        denom = math.comb(n, k)
        pmf = [
            (math.comb(s, i) * math.comb(n - s, k - i)) / denom for i in range(k + 1)
        ]
        chance = _convolve(chance, pmf)
        cand_passed += x
        cand_runs += k
        base_passed += b
        base_runs += m
    p_value = sum(chance[cand_passed:]) if cand_runs > 0 else 1.0
    return p_value, cand_passed, cand_runs, base_passed, base_runs


def _exact_regression_p(
    base_judged: Sequence[str], cand_judged: Sequence[str]
) -> float:
    """One-sided exact hypergeometric p-value for a drop across judged trials."""
    m = len(base_judged)
    k = len(cand_judged)
    if m == 0 or k == 0:
        return 1.0
    x = sum(1 for o in cand_judged if o == "passed")
    b = sum(1 for o in base_judged if o == "passed")
    s = x + b
    n = k + m
    denom = math.comb(n, k)
    return sum(
        (math.comb(s, i) * math.comb(n - s, k - i)) / denom for i in range(x + 1)
    )


def _merge_allowed_models(seen_models: Sequence[str], constraints: Any) -> list[str]:
    """Combine observed baseline models with approved constraint models, deduped by
    ``model_key``, refusing lists past ``ALLOWED_MODELS_MAX``."""
    approved_models = (
        list(constraints.model.approved) if constraints.model.mode == "approved" else []
    )
    merged: list[str] = []
    seen_keys: set[str] = set()
    for name in [*seen_models, *approved_models]:
        key = model_key(name)
        if key not in seen_keys:
            seen_keys.add(key)
            merged.append(name)
    if len(merged) > ALLOWED_MODELS_MAX:
        raise HostedHarnessError(
            "fix_verify_too_many_models",
            (
                f"Too many distinct allowed models ({len(merged)},"
                f" max {ALLOWED_MODELS_MAX})."
            ),
            status_code=422,
        )
    return merged


def _measured_median(values: Sequence[float | None]) -> float | None:
    """Median when every value is a finite number; None when empty or any is missing."""
    if not values:
        return None
    nums: list[float] = []
    for val in values:
        if val is None or not math.isfinite(val):
            return None
        nums.append(val)
    return float(statistics.median(nums))


def _safe_read_usage(run: Any) -> tuple[dict[str, CallUsage], bool]:
    """Read per-call span usage safely; returns ``(usage, unreadable)``."""
    if not isinstance(run, HostedHarnessJob):
        return {}, False
    try:
        return _read_usage(run), False
    except (TrajectDbError, TimeoutError):
        logger.warning(
            "agent_fix_verify_span_read_failed", run=str(run.id), exc_info=True
        )
        return {}, True


@dataclass
class _RunSpanMetrics:
    latency_by_call: dict[str, float | None] = field(default_factory=dict)
    repeat_latencies: dict[int, list[float | None]] = field(default_factory=dict)
    call_trial_index: dict[str, int] = field(default_factory=dict)
    call_scenario_key: dict[str, str] = field(default_factory=dict)
    usage: dict[str, CallUsage] = field(default_factory=dict)
    usage_unreadable: bool = False


def _collect_run_span_metrics(run: Any, *, read_spans: bool) -> _RunSpanMetrics:
    """Collect reply latencies and optional LLM span usage for ``run``."""
    if not isinstance(run, HostedHarnessJob):
        return _RunSpanMetrics()
    executions = list(
        HostedHarnessExecution.no_workspace_objects.filter(job=run)
        .select_related("source_scenario", "call_execution")
        .order_by("execution_key")
    )
    if not executions:
        return _RunSpanMetrics()
    calls = [execution.call_execution for execution in executions]
    latencies_ms = _reply_latencies(calls)
    metrics = _RunSpanMetrics()
    for execution in executions:
        call_id = str(execution.call_execution_id)
        ms = latencies_ms.get(execution.call_execution_id)
        latency_s = ms / 1000.0 if ms is not None and math.isfinite(ms) else None
        metrics.latency_by_call[call_id] = latency_s
        metrics.repeat_latencies.setdefault(execution.trial_index, []).append(latency_s)
        metrics.call_trial_index[call_id] = execution.trial_index
        metrics.call_scenario_key[call_id] = execution.source_scenario.scenario_key
    if read_spans:
        metrics.usage, metrics.usage_unreadable = _safe_read_usage(run)
    return metrics


def _judge_ceiling(
    *,
    what: str,
    fmt: str,
    baseline: float | None,
    candidate: float | None,
    margin_pct: int,
    floor: float | None = None,
    limit: float | None = None,
    unmeasured: str,
) -> tuple[bool, bool, CeilingNumbers, str]:
    """Judge one ceiling metric against baseline + margin, optional floor, and limit.

    Returns ``(measured, breached, numbers, detail_text)``.
    """
    if candidate is None:
        return (
            False,
            False,
            CeilingNumbers(
                baseline=baseline, candidate=None, allowed=None, limit=limit
            ),
            f"{what} unknown: {unmeasured}",
        )
    margin = None if baseline is None else baseline * (1.0 + margin_pct / 100.0)
    allowed = (
        None if margin is None else max(margin, floor if floor is not None else margin)
    )
    breached = (allowed is not None and candidate > allowed) or (
        limit is not None and candidate > limit
    )
    measured = allowed is not None or limit is not None
    numbers = CeilingNumbers(
        baseline=round(baseline, 5) if baseline is not None else None,
        candidate=round(candidate, 5),
        allowed=round(allowed, 5) if allowed is not None else None,
        limit=limit,
    )
    cand_s = fmt.format(candidate)
    parts = [f"{what} {cand_s}"]
    if allowed is None or baseline is None or margin is None:
        parts.append("baseline not measured")
    else:
        basis = "the slowest baseline repeat" if allowed > margin else f"+{margin_pct}%"
        parts.append(
            f"baseline {fmt.format(baseline)}, allowed up to {fmt.format(allowed)}"
            f" ({basis})"
        )
    if limit is not None:
        parts.append(f"limit {fmt.format(limit)}")
    verdict = (
        "over"
        if breached
        else "not verified against the baseline"
        if not measured
        else "within"
    )
    return measured, breached, numbers, f"{', '.join(parts)}: {verdict}"


def _ceilings_tier(
    req: FixRequest,
    base_metrics: _RunSpanMetrics,
    cand_metrics: _RunSpanMetrics,
) -> VerdictTier:
    """Build the ceilings tier (reply latency + agent cost) from run spans."""
    cand_keys = set(cand_metrics.call_scenario_key.values())
    if cand_keys and base_metrics.call_scenario_key:
        base_call_ids = [
            cid
            for cid, key in base_metrics.call_scenario_key.items()
            if key in cand_keys
        ]
        base_lat = _measured_median(
            [
                base_metrics.latency_by_call[cid]
                for cid in base_call_ids
                if cid in base_metrics.latency_by_call
            ]
        )
        if base_metrics.call_trial_index:
            scoped_repeats: dict[int, list[float | None]] = {}
            for cid in base_call_ids:
                if (
                    cid in base_metrics.call_trial_index
                    and cid in base_metrics.latency_by_call
                ):
                    scoped_repeats.setdefault(
                        base_metrics.call_trial_index[cid], []
                    ).append(base_metrics.latency_by_call[cid])
        else:
            scoped_repeats = base_metrics.repeat_latencies
    else:
        base_lat = _measured_median(list(base_metrics.latency_by_call.values()))
        scoped_repeats = base_metrics.repeat_latencies
    cand_lat = _measured_median(list(cand_metrics.latency_by_call.values()))
    base_slowest_repeat: float | None = None
    if base_lat is not None and scoped_repeats:
        rep_medians = [
            med
            for vals in scoped_repeats.values()
            if (med := _measured_median(vals)) is not None
        ]
        if rep_medians:
            base_slowest_repeat = max(rep_medians)

    lat_measured, lat_breached, lat_numbers, lat_text = _judge_ceiling(
        what="median reply latency",
        fmt="{:.2f} s",
        baseline=base_lat,
        candidate=cand_lat,
        margin_pct=req.reply_latency_margin_pct,
        floor=base_slowest_repeat,
        unmeasured="conversations carry no reply time",
    )

    traced_keys = {
        key
        for call_id, key in base_metrics.call_scenario_key.items()
        if (not cand_keys or key in cand_keys)
        and (u := base_metrics.usage.get(call_id)) is not None
        and (u.llm_spans > 0 or u.partial)
    }
    spans_ok = (
        req.meters_agent_cost
        and not base_metrics.usage_unreadable
        and not cand_metrics.usage_unreadable
    )
    if spans_ok:
        base_costs = [
            base_metrics.usage[cid].cost_usd if cid in base_metrics.usage else None
            for cid, key in base_metrics.call_scenario_key.items()
            if key in traced_keys
        ]
        cand_costs = [
            cand_metrics.usage[cid].cost_usd if cid in cand_metrics.usage else None
            for cid, key in cand_metrics.call_scenario_key.items()
            if key in traced_keys
        ]
        base_cost = _measured_median(base_costs)
        cand_cost = _measured_median(cand_costs)
        cost_unmeasured = "some conversations lack agent cost spans"
    else:
        base_cost = None
        cand_cost = None
        cost_unmeasured = (
            "could not read spans"
            if base_metrics.usage_unreadable or cand_metrics.usage_unreadable
            else "this agent isn't traced"
        )

    cost_measured, cost_breached, cost_numbers, cost_text = _judge_ceiling(
        what="median agent cost per conversation",
        fmt="${:.5f}",
        baseline=base_cost,
        candidate=cand_cost,
        margin_pct=req.cost_margin_pct,
        limit=req.cost_limit_usd,
        unmeasured=cost_unmeasured,
    )

    lat_status = "failed" if lat_breached else "passed" if lat_measured else "skipped"
    cost_status = (
        "failed" if cost_breached else "passed" if cost_measured else "skipped"
    )
    status = (
        "failed"
        if lat_breached or cost_breached
        else "passed"
        if lat_measured and cost_measured
        else "skipped"
    )
    return VerdictTier(
        name="ceilings",
        status=status,
        detail=f"{lat_text}; {cost_text}",
        parts=[
            VerdictTierPart(name="reply latency", status=lat_status, detail=lat_text),
            VerdictTierPart(name="agent cost", status=cost_status, detail=cost_text),
        ],
        latency=lat_numbers,
        cost=cost_numbers,
    )


def _model_lock_tier(
    req: FixRequest,
    base_metrics: _RunSpanMetrics,
    cand_metrics: _RunSpanMetrics,
) -> VerdictTier:
    """Build the model-lock tier from the check run's LLM spans."""
    if not req.observes_models or not req.allowed_models:
        return VerdictTier(
            name="model-lock",
            status="skipped",
            detail="not verified: the agent's model calls are not traced",
        )
    if cand_metrics.usage_unreadable or not cand_metrics.call_scenario_key:
        return VerdictTier(
            name="model-lock",
            status="skipped",
            detail="not verified: could not read the candidate run's spans",
        )
    if req.recheck is not None and base_metrics.usage_unreadable:
        return VerdictTier(
            name="model-lock",
            status="skipped",
            detail="not verified: could not read the baseline run's spans",
        )
    raw_allowed = list(req.allowed_models)
    if req.recheck is not None:
        raw_allowed.extend(models_called(base_metrics.usage))
    allowed_names: list[str] = []
    allowed: set[str] = set()
    for model in raw_allowed:
        key = model_key(model)
        if key not in allowed:
            allowed.add(key)
            allowed_names.append(model)
    outside = sorted(
        {
            model
            for usage in cand_metrics.usage.values()
            for model in usage.models
            if model_key(model) not in allowed
        }
    )
    if outside:
        return VerdictTier(
            name="model-lock",
            status="failed",
            detail=(
                f"model lock broken: calls went to {', '.join(outside)};"
                f" allowed: {', '.join(allowed_names)}"
            ),
        )
    traced_keys = {
        key
        for call_id, key in base_metrics.call_scenario_key.items()
        if (u := base_metrics.usage.get(call_id)) is not None
        and (u.llm_spans > 0 or u.partial)
    }
    traced_calls = [
        cid for cid, key in cand_metrics.call_scenario_key.items() if key in traced_keys
    ]
    partial = sum(
        1
        for cid in traced_calls
        if (u := cand_metrics.usage.get(cid)) is not None and u.partial
    )
    silent = sum(
        1
        for cid in traced_calls
        if (u := cand_metrics.usage.get(cid)) is None
        or (u.llm_spans == 0 and not u.partial)
    )
    if silent > 0 or partial > 0 or not cand_metrics.usage:
        return VerdictTier(
            name="model-lock",
            status="skipped",
            detail="not verified: some conversations did not export model calls",
        )
    return VerdictTier(
        name="model-lock",
        status="passed",
        detail=(
            f"every model call in {len(cand_metrics.usage)} conversation(s) named an"
            f" allowed model ({', '.join(allowed_names)})"
        ),
    )


def _estimated_verify_budget_usd(
    environment: HostedHarnessJob, scenario_count: int, *, runs: int = 1
) -> Decimal:
    """Worst-case simulation and eval budget for a sandbox-free verification run."""
    evals = (
        len(runnable_eval_config_ids(environment.run_test_id))
        if environment.run_test_id is not None
        else 0
    )
    per_execution = Decimal(
        settings.AGENT_FIX_WORST_CASE_USD_PER_EXECUTION
    ) + evals * Decimal(settings.AGENT_FIX_WORST_CASE_USD_PER_EVAL)
    estimated = Decimal(max(1, scenario_count) * max(1, runs)) * per_execution
    max_usd = Decimal(BUDGET_CREDITS_MAX)
    return min(max_usd, max(Decimal("0.01"), estimated.quantize(Decimal("0.0001"))))


def start_verify_change(
    source_run: HostedHarnessJob,
    *,
    agent_version_id: UUID,
    summary: str = "",
    user: Any,
    notify_me: bool = False,
) -> AgentFixRun:
    """Start a sandbox-free verification of ``agent_version_id`` against ``source_run``.

    Works for both code agents (GitHub/archive) and hosted agents (Vapi/Retell/endpoint).
    Billed as a simulation check run with no LLM proposer calls. Held-back cases are
    always computed deterministically and never zeroed for browser sessions.
    """
    environment = source_run.environment
    if environment is None or environment.deleted:
        raise HostedHarnessError(
            "fix_source_not_a_run",
            "Verify a change starts from a finished run.",
            status_code=422,
        )
    if environment.state != HostedHarnessJob.State.COMPLETED:
        raise HostedHarnessError(
            "environment_not_ready",
            "This environment must finish building before you can verify a change.",
            status_code=409,
        )
    if source_run.state not in FINISHED_RUN_STATES:
        raise HostedHarnessError(
            "fix_source_running",
            "This run is still going. Verify a change once it finishes.",
            status_code=409,
        )
    base_version_id = source_run.agent_version_id or environment.agent_version_id
    base_version = (
        AgentVersion.no_workspace_objects.select_related("agent_definition")
        .filter(id=base_version_id)
        .first()
        if base_version_id is not None
        else None
    )
    if base_version is None:
        raise HostedHarnessError(
            "environment_agent_unversioned",
            "This baseline run has no saved agent version to compare against.",
            status_code=422,
        )
    candidate_version = (
        AgentVersion.no_workspace_objects.filter(
            Q(workspace_id=environment.workspace_id) | Q(workspace__isnull=True),
            id=agent_version_id,
            agent_definition_id=base_version.agent_definition_id,
            organization_id=environment.organization_id,
            deleted=False,
        )
        .exclude(
            harness_runtime__preflight_status=HarnessAgentVersionRuntime.PreflightStatus.DISCARDED
        )
        .first()
    )
    if candidate_version is None:
        raise HostedHarnessError(
            "fix_verify_version_not_found",
            "Selected agent version does not belong to this environment's agent.",
            status_code=404,
        )
    if candidate_version.id == base_version.id:
        raise HostedHarnessError(
            "fix_verify_same_version",
            "Pick a different agent version than the baseline run's version.",
            status_code=422,
        )
    if blocked := active_fix_blocker(environment):
        raise blocked
    counted = used_verify_runs(source_run)
    if refused := attempts_used(len(counted)):
        raise refused
    if _version_already_checked(counted, candidate_version.id):
        raise HostedHarnessError(
            "fix_verify_version_checked",
            f"Version v{candidate_version.version_number} was already checked against"
            " this baseline run.",
            status_code=409,
        )
    split = compute_verify_split(source_run)
    if not split.target_keys:
        raise HostedHarnessError(
            "fix_verify_no_scenarios",
            "This baseline run has no scenarios to verify against.",
            status_code=422,
        )
    if split.flaky_only:
        raise HostedHarnessError(
            "fix_verify_nothing_to_fix",
            "Every failing scenario in this baseline run passed in most of its trials,"
            " so no change can show a fix against it. Pick a run where a scenario"
            " failed most of its trials.",
            status_code=422,
        )
    target_keys = split.target_keys[:SCENARIOS_MAX]
    target_set = set(target_keys)
    held_back = [key for key in split.held_back_keys if key in target_set]
    protected_keys = split.protected_keys[:SCENARIOS_MAX]
    base_rows = scenario_results(source_run)
    base_by_key = {row.key: row for row in base_rows}
    cap = max_executions_per_run()
    trials = _verify_trials(environment, source_run, base_rows=base_rows)
    all_keys = list(dict.fromkeys([*held_back, *target_keys, *protected_keys]))
    if len(all_keys) * trials > cap:
        raise HostedHarnessError(
            "fix_verify_too_many_scenarios",
            f"This baseline run has {len(all_keys)} scenarios to check {trials} times"
            f" each, above the {cap}-call limit.",
            status_code=422,
        )
    clean_summary = (summary or "").strip()[:OUTSIDE_SUMMARY_MAX]
    # Outside the transaction: usage check and span reads may contact external services.
    require_harness_call_usage(environment)
    source_usage = source_run_usage(source_run)
    seen_models = models_called(source_usage)
    constraints = read_epoch_constraints(base_version.agent_definition)
    allowed_models = _merge_allowed_models(seen_models, constraints)
    spread_pts = _baseline_spread_pts(target_keys, base_by_key)
    estimated_budget_usd = _estimated_verify_budget_usd(
        environment, len(all_keys), runs=trials
    )
    with transaction.atomic():
        advisory_xact_lock(
            f"simulate.agent_fix.org_admission:{environment.organization_id}"
        )
        advisory_xact_lock(f"agent-fix-verify:{environment.id}")
        if blocked := active_fix_blocker(environment):
            raise blocked
        previous_runs = list(verify_mode_runs(source_run))
        counted = used_verify_runs(source_run)
        if refused := attempts_used(len(counted)):
            raise refused
        if _version_already_checked(counted, candidate_version.id):
            raise HostedHarnessError(
                "fix_verify_version_checked",
                f"Version v{candidate_version.version_number} was already checked"
                " against this baseline run.",
                status_code=409,
            )
        enforce_org_epoch_admission(
            environment.organization_id,
            requested_budget_usd=estimated_budget_usd,
            count_queue=False,
            count_monthly_runs=False,
            check_rate=True,
        )
        previous = previous_runs[-1] if previous_runs else None
        attempt_number = len(counted) + 1
        fix_request = FixRequest(
            target_scenario_keys=target_keys,
            protected_scenario_keys=protected_keys,
            held_back_scenario_keys=held_back,
            locked_version_id=split.locked_version_id,
            failing_sub_goals=split.failing_sub_goals,
            surfaces=[Surface.PROMPT],
            locked_paths=[],
            allowed_models=allowed_models,
            reply_latency_margin_pct=constraints.reply_latency_margin_pct,
            cost_margin_pct=constraints.cost_margin_pct,
            observes_models=bool(seen_models),
            meters_agent_cost=bool(source_usage),
            budget_usd=float(estimated_budget_usd),
            max_minutes=default_max_minutes(split.total_count * trials),
            evidence=evidence_origins(environment, target_keys),
            verify_change=VerifyChangeSpec(
                candidate_agent_version_id=candidate_version.id,
                candidate_version_number=candidate_version.version_number,
                summary=clean_summary,
                number=attempt_number,
            ),
        ).validate_disjoint_scenario_keys()
        plan = {
            "target": max(0, len(target_keys) - len(held_back)),
            "held_back": len(held_back),
            "must_pass": len(protected_keys),
            "protected": len(protected_keys),
            "max_candidates": OUTSIDE_ATTEMPTS_MAX,
            "repeats": trials,
            "baseline_spread_pts": spread_pts,
        }
        try:
            fix_run = AgentFixRun.no_workspace_objects.create(
                organization_id=environment.organization_id,
                workspace_id=environment.workspace_id,
                environment=environment,
                source_run=source_run,
                base_agent_version_id=base_version.id,
                suite_version_id=source_run.suite_version_id,
                attempt_of=previous,
                created_by=user,
                state=AgentFixRun.State.RUNNING,
                stage="verify",
                step=FixStep.VERIFY.value,
                plan=plan,
                request=fix_request.model_dump(mode="json"),
                started_at=timezone.now(),
                notify_user_ids=[str(user.id)] if notify_me and user else [],
            )
        except IntegrityError as exc:
            if "uniq_active_agent_fix_per_environment" not in str(exc):
                raise
            raise HostedHarnessError(
                "fix_run_active",
                "this environment already has an epoch in progress",
                status_code=409,
            ) from exc
        AgentFixCandidate.no_workspace_objects.create(
            fix_run=fix_run,
            attempt=1,
            agent_version=candidate_version,
            patch_object_key="",
            summary=clean_summary
            or f"Your change in v{candidate_version.version_number}",
            outcome=CandidateOutcome.PENDING.value,
        )
        fix_run_id = str(fix_run.id)
        schedule_epoch_update(fix_run, event="created")
        transaction.on_commit(lambda: _start_verify_workflow(fix_run_id))
    logger.info(
        "agent_fix_verify_started",
        fix_run=str(fix_run.id),
        environment=str(environment.id),
        candidate_version=str(candidate_version.id),
        attempt=attempt_number,
    )
    fix_run.refresh_from_db()
    return fix_run


def _start_verify_workflow(
    fix_run_id: str, *, needs_recheck_prepare: bool = False
) -> None:
    try:
        start_agent_fix_verify_workflow(
            fix_run_id, needs_recheck_prepare=needs_recheck_prepare
        )
    except Exception:
        logger.exception("agent_fix_verify_workflow_start_failed", fix_run=fix_run_id)
        close_fix_run(
            fix_run_id,
            AgentFixRun.State.FAILED,
            failure={
                "code": "fix_dispatch_failed",
                "message": "the verification could not be scheduled; try again",
            },
        )


def _parse_conflicting_files(stderr: str) -> list[str]:
    files: list[str] = []
    for line in stderr.splitlines():
        text = line.strip()
        for pattern in _CONFLICT_PATTERNS:
            match = pattern.match(text)
            if match:
                path = match.group(1).strip()
                if path and path not in files:
                    files.append(path)
                break
        if len(files) >= 50:
            break
    return files


def _apply_patch_to_files(
    current_files: dict[str, bytes], patch: bytes
) -> tuple[dict[str, bytes] | None, list[str]]:
    """Run ``git apply --check`` then ``git apply`` in an isolated temporary directory
    with path-traversal, symlink, and tree-size checks. Must run in a Temporal activity,
    never in a Django HTTP request thread."""
    max_bytes = settings.AGENT_FIX_MAX_TREE_BYTES
    max_files = settings.AGENT_FIX_MAX_TREE_FILES
    with tempfile.TemporaryDirectory(prefix="agent-fix-recheck-") as temp:
        root = Path(temp).resolve()
        for rel_path, content in current_files.items():
            parts = rel_path.split("/")
            if any(part in ("", ".", "..") or part.lower() == ".git" for part in parts):
                raise HostedHarnessError(
                    "fix_tree_invalid",
                    f"the tree has an invalid path: {rel_path}",
                    status_code=400,
                )
            target = (root / rel_path).resolve()
            if not target.is_relative_to(root):
                raise HostedHarnessError(
                    "fix_tree_invalid",
                    f"the tree has an invalid path: {rel_path}",
                    status_code=400,
                )
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)

        git_env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": str(root),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CEILING_DIRECTORIES": str(root.parent),
        }
        try:
            check = subprocess.run(
                ["git", "apply", "--check", "--binary", "-"],
                cwd=str(root),
                env=git_env,
                input=patch,
                capture_output=True,
                timeout=60,
                check=False,
            )
            if check.returncode != 0:
                stderr = check.stderr.decode("utf-8", "replace")
                return None, _parse_conflicting_files(stderr)

            applied = subprocess.run(
                ["git", "apply", "--binary", "-"],
                cwd=str(root),
                env=git_env,
                input=patch,
                capture_output=True,
                timeout=60,
                check=False,
            )
            if applied.returncode != 0:
                stderr = applied.stderr.decode("utf-8", "replace")
                return None, _parse_conflicting_files(stderr)
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            raise HostedHarnessError(
                "fix_recheck_apply_unavailable",
                "Could not apply the saved patch in the worker environment. Try again.",
                status_code=503,
                retryable=True,
            ) from exc

        patched: dict[str, bytes] = {}
        total_bytes = 0
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            for name in list(dirnames):
                full_dir = Path(dirpath) / name
                if full_dir.is_symlink():
                    raise HostedHarnessError(
                        "fix_tree_invalid",
                        "the rebased patch created a symlink, which is not allowed",
                        status_code=400,
                    )
            for name in filenames:
                full = Path(dirpath) / name
                if full.is_symlink():
                    raise HostedHarnessError(
                        "fix_tree_invalid",
                        "the rebased patch created a symlink, which is not allowed",
                        status_code=400,
                    )
                rel = full.relative_to(root).as_posix()
                if any(part.lower() == ".git" for part in rel.split("/")):
                    raise HostedHarnessError(
                        "fix_tree_invalid",
                        f"the rebased patch touches a forbidden path: {rel}",
                        status_code=400,
                    )
                data = full.read_bytes()
                total_bytes += len(data)
                if len(patched) + 1 > max_files or total_bytes > max_bytes:
                    raise HostedHarnessError(
                        "fix_tree_too_large",
                        "the rebased candidate tree exceeds the size limit",
                        status_code=413,
                    )
                patched[rel] = data
        if not patched:
            raise HostedHarnessError(
                "fix_tree_empty",
                "the rebased candidate tree has no files",
                status_code=400,
            )
        return patched, []


def start_recheck_fix_run(
    original: AgentFixRun,
    *,
    user: Any,
    notify_me: bool = False,
) -> AgentFixRun:
    """Start a stale re-check of ``original``'s verified winner on the environment's
    current agent version.

    Does ZERO git/archive work in the HTTP request thread: schedules
    ``AgentFixVerifyWorkflow`` with ``needs_recheck_prepare=True`` so patch validation
    and ``git apply`` run inside the ``prepare_agent_fix_recheck`` Temporal activity.
    """
    if original.state in AgentFixRun.ACTIVE_STATES or (
        is_outside_attempt(original) and original.state != AgentFixRun.State.READY
    ):
        raise HostedHarnessError(
            "fix_recheck_not_ready",
            "Only a finished epoch with a verified winner can be re-checked.",
            status_code=409,
        )
    if original.closed_as:
        raise HostedHarnessError(
            "fix_recheck_closed",
            "Reopen this epoch before re-checking its change.",
            status_code=409,
        )
    if (original.request or {}).get("variation_parents"):
        raise HostedHarnessError(
            "fix_recheck_variations_unavailable",
            "This epoch used temporary variation scenarios that are no longer in the"
            " suite. Start a new epoch from the current version.",
            status_code=422,
        )
    winner = fix_winner(original)
    if winner is None or not winner.patch_object_key:
        raise HostedHarnessError(
            "fix_recheck_no_patch",
            "This epoch has no saved winning patch to re-check.",
            status_code=422,
        )
    if winner.pull_request_url:
        raise HostedHarnessError(
            "fix_already_shipped",
            "A pull request is already open for this epoch.",
            status_code=409,
        )
    environment = original.environment
    if environment is None or environment.deleted:
        raise HostedHarnessError(
            "fix_source_not_a_run",
            "This epoch's environment is no longer available.",
            status_code=404,
        )
    if environment.state != HostedHarnessJob.State.COMPLETED:
        raise HostedHarnessError(
            "environment_not_ready",
            "This environment must finish building before you can re-check a change.",
            status_code=409,
        )
    agent_kind(environment)
    current_version = environment.agent_version
    if current_version is None or current_version.deleted:
        raise HostedHarnessError(
            "environment_agent_unversioned",
            "This environment has no current agent version to re-check against.",
            status_code=422,
        )
    if not agent_moved_on(original):
        raise HostedHarnessError(
            "fix_not_stale",
            "The agent has not moved on since this epoch ran.",
            status_code=409,
        )
    if blocked := active_fix_blocker(environment):
        raise blocked
    all_keys = recheck_required_keys(original)
    if not all_keys:
        raise HostedHarnessError(
            "fix_verify_no_scenarios",
            "This epoch has no scenarios to re-check.",
            status_code=422,
        )
    cap = max_executions_per_run()
    if len(all_keys) > cap:
        raise HostedHarnessError(
            "fix_verify_too_many_scenarios",
            f"This re-check needs {len(all_keys)} scenarios, above the {cap}-scenario limit.",
            status_code=422,
        )
    reused_baseline = reusable_recheck_baseline(original, current_version.id, all_keys)
    require_harness_call_usage(environment)

    orig_req = FixRequest.model_validate(original.request)
    orig_number = AgentFixRun.no_workspace_objects.filter(
        environment_id=environment.id, created_at__lte=original.created_at
    ).count()
    suite_version_id = original.suite_version_id or (
        original.source_run.suite_version_id
        if original.source_run_id and original.source_run is not None
        else environment.suite_version_id
    )
    estimated_budget_usd = _estimated_verify_budget_usd(
        environment, len(all_keys), runs=2 if reused_baseline is None else 1
    )
    with transaction.atomic():
        advisory_xact_lock(
            f"simulate.agent_fix.org_admission:{environment.organization_id}"
        )
        advisory_xact_lock(f"agent-fix-recheck:{environment.id}")
        if blocked := active_fix_blocker(environment):
            raise blocked
        enforce_org_epoch_admission(
            environment.organization_id,
            requested_budget_usd=estimated_budget_usd,
            count_queue=False,
            count_monthly_runs=False,
            check_rate=True,
        )
        recheck_request = FixRequest(
            target_scenario_keys=list(orig_req.target_scenario_keys),
            protected_scenario_keys=list(orig_req.protected_scenario_keys),
            held_back_scenario_keys=list(orig_req.held_back_scenario_keys),
            locked_version_id=orig_req.locked_version_id,
            failing_sub_goals=list(orig_req.failing_sub_goals),
            surfaces=list(orig_req.surfaces),
            locked_paths=list(orig_req.locked_paths),
            allowed_models=list(orig_req.allowed_models),
            reply_latency_margin_pct=orig_req.reply_latency_margin_pct,
            cost_margin_pct=orig_req.cost_margin_pct,
            cost_limit_usd=orig_req.cost_limit_usd,
            observes_models=orig_req.observes_models,
            meters_agent_cost=orig_req.meters_agent_cost,
            budget_usd=float(estimated_budget_usd),
            max_minutes=default_max_minutes(len(all_keys)),
            evidence=list(orig_req.evidence),
            recheck=RecheckSpec(
                source_fix_run_id=original.id,
                source_fix_run_number=orig_number or None,
                source_candidate_id=winner.id,
                target_agent_version_id=current_version.id,
                target_version_number=current_version.version_number,
                reused_baseline_run_id=(
                    reused_baseline.id if reused_baseline is not None else None
                ),
            ),
        )
        plan = {
            "target": max(
                0,
                len(orig_req.target_scenario_keys)
                - len(orig_req.held_back_scenario_keys),
            ),
            "held_back": len(orig_req.held_back_scenario_keys),
            "must_pass": len(orig_req.protected_scenario_keys),
            "protected": len(orig_req.protected_scenario_keys),
            "max_candidates": 1,
            "repeats": 1,
            "baseline_spread_pts": 0,
        }
        subscribers = [str(user.id)] if notify_me and user is not None else []
        try:
            fix_run = AgentFixRun.no_workspace_objects.create(
                organization_id=environment.organization_id,
                workspace_id=environment.workspace_id,
                environment=environment,
                source_run=reused_baseline,
                base_agent_version=current_version,
                suite_version_id=suite_version_id,
                created_by=user,
                state=AgentFixRun.State.RUNNING,
                stage="recheck_prepare",
                step=FixStep.VERIFY.value,
                plan=plan,
                request=recheck_request.model_dump(mode="json"),
                started_at=timezone.now(),
                notify_user_ids=dedupe_notify_user_ids(subscribers),
            )
        except IntegrityError as exc:
            if "uniq_active_agent_fix_per_environment" not in str(exc):
                raise
            raise HostedHarnessError(
                "fix_run_active",
                "this environment already has an epoch in progress",
                status_code=409,
            ) from exc
        fix_run_id = str(fix_run.id)
        schedule_epoch_update(fix_run, event="created")
        transaction.on_commit(
            lambda: _start_verify_workflow(fix_run_id, needs_recheck_prepare=True)
        )
    logger.info(
        "agent_fix_recheck_started",
        fix_run=str(fix_run.id),
        source_fix_run=str(original.id),
        target_version=str(current_version.id),
        reused_baseline=str(reused_baseline.id) if reused_baseline else None,
    )
    fix_run.refresh_from_db()
    return fix_run


def _mark_recheck_verify_stage(fix_run: AgentFixRun) -> None:
    """Move an active recheck run onto the verify stage and push an update once."""
    with transaction.atomic():
        updated = (
            AgentFixRun.no_workspace_objects.filter(
                id=fix_run.id, state__in=AgentFixRun.ACTIVE_STATES
            )
            .exclude(stage="recheck_verify")
            .update(stage="recheck_verify", updated_at=timezone.now())
        )
        if updated:
            fix_run.stage = "recheck_verify"
            schedule_epoch_update(fix_run, event="stage_changed")


def prepare_recheck_candidate(fix_run_id: str) -> bool:
    """Temporal activity step: verify stored patch sha256, validate current version
    archive against tree limits, apply patch via ``git apply --check`` + ``git apply``,
    and create the rebased candidate ``AgentVersion``.

    Returns True if the run reached a terminal state (e.g. ``fix_patch_conflict``),
    or False when ready to proceed to check runs.
    """
    fix_run = (
        AgentFixRun.no_workspace_objects.select_related(
            "environment", "base_agent_version"
        )
        .prefetch_related("candidates__agent_version")
        .filter(id=fix_run_id)
        .first()
    )
    if fix_run is None or fix_run.state not in AgentFixRun.ACTIVE_STATES:
        return True
    if fix_run.state == AgentFixRun.State.STOPPING:
        close_fix_run(fix_run.id, AgentFixRun.State.STOPPED)
        return True

    req = FixRequest.model_validate(fix_run.request)
    spec = req.recheck
    if spec is None:
        return False
    if (
        fix_run.stage == "recheck_verify"
        and spec.rebased_candidate_version_id is not None
        and fix_run.candidates.filter(attempt=1).exists()
    ):
        return False

    existing_candidate = (
        fix_run.candidates.select_related("agent_version").filter(attempt=1).first()
    )
    if existing_candidate is not None and spec.rebased_candidate_version_id is not None:
        kind = agent_kind(fix_run.environment)
        preflight_status = kind.check(existing_candidate.agent_version)
        if preflight_status != "passed":
            close_fix_run(
                fix_run.id,
                AgentFixRun.State.FAILED,
                failure={
                    "code": "fix_recheck_preflight_failed",
                    "message": "The rebased candidate did not pass preflight checks.",
                },
            )
            return True
        _mark_recheck_verify_stage(fix_run)
        return False

    source_candidate = (
        AgentFixCandidate.no_workspace_objects.select_related("fix_run")
        .filter(id=spec.source_candidate_id, fix_run_id=spec.source_fix_run_id)
        .first()
    )
    if source_candidate is None:
        close_fix_run(
            fix_run.id,
            AgentFixRun.State.FAILED,
            failure={
                "code": "fix_recheck_source_missing",
                "message": "The original winning candidate is no longer available.",
            },
        )
        return True

    target_runtime = HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version_id=spec.target_agent_version_id
    ).first()
    if target_runtime is None:
        close_fix_run(
            fix_run.id,
            AgentFixRun.State.FAILED,
            failure={
                "code": "fix_recheck_target_missing",
                "message": "The current agent version has no readable source runtime.",
            },
        )
        return True

    try:
        # 1) Verify original patch digest (sha256).
        original_patch = verified_candidate_patch(source_candidate)
        # 2) Acquire current agent version source archive and validate tree limits.
        current_archive, current_commit = acquire_source_archive(
            fix_run.organization_id,
            fix_run.workspace_id,
            version_source(target_runtime),
            label=f"recheck-{fix_run.id}",
        )
        current = archive_tree(current_archive)
        # Keep links out of the scratch directory; only regular files can change.
        patched_files, conflicting_files = _apply_patch_to_files(
            current.files, original_patch
        )
        if patched_files is None:
            file_list = (
                f" ({', '.join(conflicting_files[:5])})" if conflicting_files else ""
            )
            close_fix_run(
                fix_run.id,
                AgentFixRun.State.FAILED,
                failure={
                    "code": "fix_patch_conflict",
                    "message": (
                        "The saved change conflicts with the current agent version"
                        f" and cannot apply cleanly{file_list}."
                    ),
                    "conflicting_files": conflicting_files,
                },
            )
            return True
        rebased = ArchiveTree(patched_files, current.links)
        rebased_patch = candidate_patch(current.files, rebased.files, req.locked_paths)
        patch_key = store_candidate_patch(fix_run, 1, rebased_patch)
        counted = counted_files(fix_run, rebased_patch)
        kind = agent_kind(fix_run.environment)
        prepared = kind.prepare_candidate(
            fix_run, rebased.files, attempt=1, links=rebased.links
        )
    except HostedHarnessError as exc:
        if exc.retryable:
            raise
        close_fix_run(
            fix_run.id,
            AgentFixRun.State.FAILED,
            failure={"code": exc.code, "message": exc.message},
        )
        return True

    with transaction.atomic():
        locked = AgentFixRun.no_workspace_objects.select_for_update().get(id=fix_run.id)
        if locked.state not in AgentFixRun.ACTIVE_STATES:
            return True
        if locked.state == AgentFixRun.State.STOPPING:
            locked.state = AgentFixRun.State.STOPPED
            locked.finished_at = timezone.now()
            locked.save(update_fields=["state", "finished_at", "updated_at"])
            schedule_epoch_update(locked, event="state_changed")
            transaction.on_commit(lambda: notify_fix_run_completed(locked.id))
            return True
        candidate = locked.candidates.filter(attempt=1).first()
        if candidate is None:
            version = kind.candidate_version(locked, prepared, attempt=1)
            candidate = AgentFixCandidate.no_workspace_objects.create(
                fix_run=locked,
                attempt=1,
                agent_version=version,
                patch_object_key=patch_key,
                changed_files=(
                    None if counted is None else [list(one) for one in counted]
                ),
                summary=source_candidate.summary,
                outcome=CandidateOutcome.PENDING.value,
            )
        updated_recheck = {
            **(locked.request.get("recheck") or {}),
            "rebased_candidate_version_id": str(candidate.agent_version_id),
            "rebased_base_commit": current_commit
            or str((target_runtime.source or {}).get("commit_sha") or ""),
        }
        locked.request = {**locked.request, "recheck": updated_recheck}
        locked.save(update_fields=["request", "updated_at"])

    preflight_status = kind.check(candidate.agent_version)
    if preflight_status != "passed":
        close_fix_run(
            fix_run.id,
            AgentFixRun.State.FAILED,
            failure={
                "code": "fix_recheck_preflight_failed",
                "message": "The rebased candidate did not pass preflight checks.",
            },
        )
        return True
    _mark_recheck_verify_stage(fix_run)
    return False


def _in_most_trials(row: LaunchScenario | None) -> bool | None:
    """A scenario's result in most of its trials, the one rule both versions are read by."""
    return majority_passed(row.trial_outcomes) if row is not None else None


def _pass_rate(
    keys: Sequence[str], results_by_key: Mapping[str, LaunchScenario]
) -> tuple[int, int, float]:
    judged = [
        verdict
        for key in keys
        if (verdict := _in_most_trials(results_by_key.get(key))) is not None
    ]
    if not judged:
        return 0, 0, 0.0
    passed = sum(judged)
    return passed, len(judged), passed / len(judged)


def _below_valid_floor(judged: int, total: int) -> bool:
    return total == 0 or (judged / total) < MIN_VALID_SHARE


def advance_verify_change(fix_run_id: str) -> bool:
    """Advance a sandbox-free verification run by one tick.

    Creates and dispatches the candidate check run if absent, polls while running,
    enforces the time deadline, and computes the verdict once finished.
    Returns True when the run is terminal and needs no more ticks.
    """
    fix_run = (
        AgentFixRun.no_workspace_objects.select_related(
            "environment", "source_run", "base_agent_version"
        )
        .prefetch_related("candidates__agent_version")
        .filter(id=fix_run_id)
        .first()
    )
    if fix_run is None or fix_run.state not in AgentFixRun.ACTIVE_STATES:
        return True
    if fix_run.state == AgentFixRun.State.STOPPING:
        close_fix_run(fix_run.id, AgentFixRun.State.STOPPED)
        return True
    req = FixRequest.model_validate(fix_run.request)
    if req.recheck is not None:
        return _advance_recheck(fix_run, req)
    source_run = fix_run.source_run
    if source_run is None or source_run.deleted:
        close_fix_run(
            fix_run.id,
            AgentFixRun.State.FAILED,
            failure={
                "code": "fix_source_deleted",
                "message": "the baseline run was deleted",
            },
        )
        return True
    spec = req.verify_change
    if spec is None:
        close_fix_run(
            fix_run.id,
            AgentFixRun.State.FAILED,
            failure={
                "code": "fix_verify_invalid",
                "message": "verification request is missing its version",
            },
        )
        return True

    check_run = (
        HostedHarnessJob.no_workspace_objects.filter(
            fix_run=fix_run, agent_version_id=spec.candidate_agent_version_id
        )
        .order_by("-created_at")
        .first()
    )
    if check_run is None:
        cap = max_executions_per_run()
        all_keys = list(
            dict.fromkeys(
                [
                    *req.held_back_scenario_keys,
                    *req.target_scenario_keys,
                    *req.protected_scenario_keys,
                ]
            )
        )
        # Frozen at start; a run started before trials were repeated keeps its one trial.
        trials = int((fix_run.plan or {}).get("repeats") or 1)
        if len(all_keys) * trials > cap:
            close_fix_run(
                fix_run.id,
                AgentFixRun.State.FAILED,
                failure={
                    "code": "fix_verify_too_many_scenarios",
                    "message": (
                        f"This verification needs {len(all_keys)} scenarios {trials}"
                        f" times each, above the {cap}-call limit."
                    ),
                },
            )
            return True
        try:
            check_run, _created = create_selected_harness_run(
                fix_run.environment,
                scenario_keys=all_keys,
                trials=trials,
                # The baseline run's seed: the same seed draws the same personas again.
                seed=source_run.seed,
                idempotency_key=f"verify-change:{fix_run.id}",
                picks=VersionPicks(
                    agent_version_id=spec.candidate_agent_version_id,
                    environment_version_id=source_run.environment_version_id,
                    suite_version_id=fix_run.suite_version_id
                    or source_run.suite_version_id,
                ),
                fix_run=fix_run,
                for_agent_fix=True,
                apply_policy=False,
            )
        except HostedHarnessError as exc:
            close_fix_run(
                fix_run.id,
                AgentFixRun.State.FAILED,
                failure={"code": exc.code, "message": exc.message},
            )
            return True
        if check_run.fix_label != VERIFY_CHECK_LABEL:
            HostedHarnessJob.no_workspace_objects.filter(id=check_run.id).update(
                fix_label=VERIFY_CHECK_LABEL
            )
            check_run.fix_label = VERIFY_CHECK_LABEL
        if check_run.state == HostedHarnessJob.State.QUEUED:
            _dispatch_check_run(check_run)
        return False

    if check_run.fix_label != VERIFY_CHECK_LABEL:
        HostedHarnessJob.no_workspace_objects.filter(id=check_run.id).update(
            fix_label=VERIFY_CHECK_LABEL
        )
        check_run.fix_label = VERIFY_CHECK_LABEL

    if check_run.state not in FINISHED_RUN_STATES:
        deadline = (fix_run.started_at or fix_run.created_at) + timedelta(
            minutes=req.max_minutes
        )
        if timezone.now() >= deadline:
            close_fix_run(
                fix_run.id,
                AgentFixRun.State.FAILED,
                failure={
                    "code": "fix_verify_timeout",
                    "message": f"verification took over {req.max_minutes} minutes",
                },
            )
            return True
        # Re-dispatch if still QUEUED (idempotent via Temporal USE_EXISTING) so a crash
        # between create_selected_harness_run and dispatch never strands the check run.
        if check_run.state == HostedHarnessJob.State.QUEUED:
            _dispatch_check_run(check_run)
        return False

    if check_run.state == HostedHarnessJob.State.CANCELED:
        close_fix_run(fix_run.id, AgentFixRun.State.STOPPED)
        return True
    if check_run.state != HostedHarnessJob.State.COMPLETED:
        failure = check_run.failure if isinstance(check_run.failure, Mapping) else {}
        close_fix_run(
            fix_run.id,
            AgentFixRun.State.FAILED,
            failure={
                "code": str(failure.get("code") or "fix_verify_check_failed"),
                "message": str(
                    failure.get("message")
                    or "The verification check run did not finish."
                ),
            },
        )
        return True

    return _score_and_finish(fix_run, source_run, check_run, req)


def _advance_recheck(fix_run: AgentFixRun, req: FixRequest) -> bool:
    """Advance a stale re-check run: optional step-1 baseline on the current version
    (skipped when a matching baseline run was reused), then step-2 check run on the
    rebased candidate version, then score and finish."""
    spec = req.recheck
    assert spec is not None
    if spec.rebased_candidate_version_id is None:
        if prepare_recheck_candidate(str(fix_run.id)):
            return True
        fix_run.refresh_from_db()
        req = FixRequest.model_validate(fix_run.request)
        spec = req.recheck
        if spec is None or spec.rebased_candidate_version_id is None:
            close_fix_run(
                fix_run.id,
                AgentFixRun.State.FAILED,
                failure={
                    "code": "fix_recheck_prepare_failed",
                    "message": "Rebased candidate could not be prepared.",
                },
            )
            return True

    all_keys = list(
        dict.fromkeys(
            [
                *req.held_back_scenario_keys,
                *req.target_scenario_keys,
                *req.protected_scenario_keys,
            ]
        )
    )
    deadline = (fix_run.started_at or fix_run.created_at) + timedelta(
        minutes=req.max_minutes
    )

    # Step 1: Resolve baseline run (reused user run or 2-step baseline check run).
    baseline_run: HostedHarnessJob | None = None
    if spec.reused_baseline_run_id is not None:
        baseline_run = fix_run.source_run
        if (
            baseline_run is None
            or baseline_run.deleted
            or baseline_run.state != HostedHarnessJob.State.COMPLETED
        ):
            close_fix_run(
                fix_run.id,
                AgentFixRun.State.FAILED,
                failure={
                    "code": "fix_source_deleted",
                    "message": "The baseline run for this re-check is no longer available.",
                },
            )
            return True
    else:
        baseline_run = (
            HostedHarnessJob.no_workspace_objects.filter(
                fix_run=fix_run,
                agent_version_id=spec.target_agent_version_id,
                fix_label=RECHECK_BASELINE_LABEL,
            )
            .order_by("-created_at")
            .first()
        )
        if baseline_run is None:
            try:
                baseline_run, _ = create_selected_harness_run(
                    fix_run.environment,
                    scenario_keys=all_keys,
                    trials=1,
                    idempotency_key=f"recheck-base:{fix_run.id}",
                    picks=VersionPicks(
                        agent_version_id=spec.target_agent_version_id,
                        environment_version_id=fix_run.environment.environment_version_id,
                        suite_version_id=fix_run.suite_version_id
                        or fix_run.environment.suite_version_id,
                    ),
                    fix_run=fix_run,
                    for_agent_fix=True,
                )
            except HostedHarnessError as exc:
                close_fix_run(
                    fix_run.id,
                    AgentFixRun.State.FAILED,
                    failure={"code": exc.code, "message": exc.message},
                )
                return True
            HostedHarnessJob.no_workspace_objects.filter(id=baseline_run.id).update(
                fix_label=RECHECK_BASELINE_LABEL
            )
            if baseline_run.state == HostedHarnessJob.State.QUEUED:
                _dispatch_check_run(baseline_run)
            return False
        if baseline_run.state not in FINISHED_RUN_STATES:
            if timezone.now() >= deadline:
                close_fix_run(
                    fix_run.id,
                    AgentFixRun.State.FAILED,
                    failure={
                        "code": "fix_verify_timeout",
                        "message": f"re-check took over {req.max_minutes} minutes",
                    },
                )
                return True
            if baseline_run.state == HostedHarnessJob.State.QUEUED:
                _dispatch_check_run(baseline_run)
            return False
        if baseline_run.state == HostedHarnessJob.State.CANCELED:
            close_fix_run(fix_run.id, AgentFixRun.State.STOPPED)
            return True
        if baseline_run.state != HostedHarnessJob.State.COMPLETED:
            failure = (
                baseline_run.failure
                if isinstance(baseline_run.failure, Mapping)
                else {}
            )
            close_fix_run(
                fix_run.id,
                AgentFixRun.State.FAILED,
                failure={
                    "code": str(failure.get("code") or "fix_recheck_baseline_failed"),
                    "message": str(
                        failure.get("message")
                        or "The current-version baseline check run did not finish."
                    ),
                },
            )
            return True
        if fix_run.source_run_id is None:
            AgentFixRun.no_workspace_objects.filter(
                id=fix_run.id, source_run__isnull=True
            ).update(source_run=baseline_run)
            fix_run.source_run = baseline_run

    # Step 2: Run the rebased candidate on the same environment/suite version.
    cand_run = (
        HostedHarnessJob.no_workspace_objects.filter(
            fix_run=fix_run,
            agent_version_id=spec.rebased_candidate_version_id,
            fix_label=RECHECK_CANDIDATE_LABEL,
        )
        .order_by("-created_at")
        .first()
    )
    if cand_run is None:
        try:
            cand_run, _ = create_selected_harness_run(
                fix_run.environment,
                scenario_keys=all_keys,
                trials=1,
                idempotency_key=f"recheck-cand:{fix_run.id}",
                picks=VersionPicks(
                    agent_version_id=spec.rebased_candidate_version_id,
                    environment_version_id=baseline_run.environment_version_id,
                    suite_version_id=baseline_run.suite_version_id,
                ),
                fix_run=fix_run,
                for_agent_fix=True,
            )
        except HostedHarnessError as exc:
            close_fix_run(
                fix_run.id,
                AgentFixRun.State.FAILED,
                failure={"code": exc.code, "message": exc.message},
            )
            return True
        HostedHarnessJob.no_workspace_objects.filter(id=cand_run.id).update(
            fix_label=RECHECK_CANDIDATE_LABEL
        )
        if cand_run.state == HostedHarnessJob.State.QUEUED:
            _dispatch_check_run(cand_run)
        return False

    if cand_run.state not in FINISHED_RUN_STATES:
        if timezone.now() >= deadline:
            close_fix_run(
                fix_run.id,
                AgentFixRun.State.FAILED,
                failure={
                    "code": "fix_verify_timeout",
                    "message": f"re-check took over {req.max_minutes} minutes",
                },
            )
            return True
        if cand_run.state == HostedHarnessJob.State.QUEUED:
            _dispatch_check_run(cand_run)
        return False

    if cand_run.state == HostedHarnessJob.State.CANCELED:
        close_fix_run(fix_run.id, AgentFixRun.State.STOPPED)
        return True
    if cand_run.state != HostedHarnessJob.State.COMPLETED:
        failure = cand_run.failure if isinstance(cand_run.failure, Mapping) else {}
        close_fix_run(
            fix_run.id,
            AgentFixRun.State.FAILED,
            failure={
                "code": str(failure.get("code") or "fix_verify_check_failed"),
                "message": str(
                    failure.get("message")
                    or "The re-check candidate run did not finish."
                ),
            },
        )
        return True

    return _score_and_finish(fix_run, baseline_run, cand_run, req)


def _score_and_finish(
    fix_run: AgentFixRun,
    source_run: HostedHarnessJob,
    check_run: HostedHarnessJob,
    req: FixRequest,
) -> bool:
    candidate = next(iter(fix_run.candidates.all()), None)
    if candidate is None:
        close_fix_run(
            fix_run.id,
            AgentFixRun.State.FAILED,
            failure={
                "code": "fix_verify_no_candidate",
                "message": "verification has no candidate to score",
            },
        )
        return True

    base_by_key = {row.key: row for row in scenario_results(source_run)}
    cand_by_key = {row.key: row for row in scenario_results(check_run)}

    held_keys = [
        key
        for key in req.held_back_scenario_keys
        if key in cand_by_key or key in base_by_key
    ]
    held_set = set(held_keys)
    target_keys = [key for key in req.target_scenario_keys if key not in held_set]
    target_eval_keys = target_keys or list(req.target_scenario_keys)

    base_t_pass, base_t_n, base_target_rate = _pass_rate(target_eval_keys, base_by_key)
    cand_t_pass, cand_t_n, cand_target_rate = _pass_rate(target_eval_keys, cand_by_key)

    base_h_pass = base_h_n = cand_h_pass = cand_h_n = 0
    base_held_rate = cand_held_rate = 0.0
    if held_keys:
        base_h_pass, base_h_n, base_held_rate = _pass_rate(held_keys, base_by_key)
        cand_h_pass, cand_h_n, cand_held_rate = _pass_rate(held_keys, cand_by_key)

    to_fix = [
        key
        for key in target_eval_keys
        if _in_most_trials(base_by_key.get(key)) is not True
    ]
    fix_set = set(to_fix)
    to_keep = [key for key in target_eval_keys if key not in fix_set]
    has_target_failures = any(
        base_by_key[key].failing_sub_goals
        for key in target_eval_keys
        if key in base_by_key
    )
    # When no target has failing sub-goals and this is not a re-check, the selector
    # collapses held-back and must-pass into target_scenario_keys. Whenever that
    # target set carries baseline-passing scenarios (to_keep) — whether all-passing
    # or mixed with errored/eval-only-failed scenarios — require every target to be
    # judged so an unjudged case can never slip through accepted.
    regression_check = bool(to_keep) and req.recheck is None and not has_target_failures

    target_total = len(target_eval_keys)
    held_total = len(held_keys)
    target_short = (
        cand_t_n < target_total
        if regression_check
        else _below_valid_floor(cand_t_n, target_total)
    )
    held_short = bool(held_keys) and (
        cand_h_n < held_total
        if regression_check
        else _below_valid_floor(cand_h_n, held_total)
    )
    if target_short or held_short:
        shortfalls: list[str] = []
        short_keys: list[str] = []
        if target_short:
            shortfalls.append(f"target {cand_t_n}/{target_total} judged")
            short_keys.extend(target_eval_keys)
        if held_short:
            shortfalls.append(f"held-back {cand_h_n}/{held_total} judged")
            short_keys.extend(held_keys)
        unjudged_keys = [
            key
            for key in dict.fromkeys(short_keys)
            if _in_most_trials(cand_by_key.get(key)) is None
        ]
        dominant_error = dominant_unjudged_failure(check_run, unjudged_keys)
        floor_pct = 100 if regression_check else round(MIN_VALID_SHARE * 100)
        detail = f"{', '.join(shortfalls)}; need at least {floor_pct}%"
        if dominant_error is not None:
            error_code, error_count = dominant_error
            detail = f"{detail}; dominant error: {error_code} ({error_count})"
        close_fix_run(
            fix_run.id,
            AgentFixRun.State.FAILED,
            failure={
                "code": "fix_verify_unjudged",
                "message": f"Too few verification scenarios were judged ({detail}).",
            },
        )
        logger.warning(
            "agent_fix_verify_unjudged",
            fix_run=str(fix_run.id),
            check_run=str(check_run.id),
            target_judged=cand_t_n,
            target_total=target_total,
            held_judged=cand_h_n,
            held_total=held_total,
            dominant_error=dominant_error[0] if dominant_error is not None else None,
            dominant_error_count=dominant_error[1] if dominant_error is not None else 0,
        )
        return True

    target_pass_rate = (round(base_target_rate, 4), round(cand_target_rate, 4))
    held_back_pass_rate: tuple[float, float] | None = (
        (round(base_held_rate, 4), round(cand_held_rate, 4)) if held_keys else None
    )

    must_pass_regressions: list[str] = []
    must_pass_within_noise: list[str] = []
    for key in req.protected_scenario_keys:
        base_row = base_by_key.get(key)
        cand_row = cand_by_key.get(key)
        cand_passed = _in_most_trials(cand_row)
        if base_row is not None and _in_most_trials(base_row) is True:
            base_judged = [
                o for o in base_row.trial_outcomes if o in ("passed", "failed")
            ]
            base_always = bool(base_judged) and all(o == "passed" for o in base_judged)
            # A case missing from the check run is unjudged, like one with undecided trials.
            if cand_row is None or cand_passed is None:
                must_pass_regressions.append(f"{key}: unjudged")
            elif cand_passed is False:
                cand_judged = [
                    o for o in cand_row.trial_outcomes if o in ("passed", "failed")
                ]
                cand_passed_count = sum(1 for o in cand_judged if o == "passed")
                labels = (
                    [f"{key}: {sub_goal}" for sub_goal in cand_row.failing_sub_goals]
                    if cand_row.failing_sub_goals
                    else [f"{key}: failed"]
                )
                # Always-passed cases get no noise allowance; a flaky baseline case
                # is within noise only when a one-sided exact drop test stays above
                # the screen bar and the candidate still passes at least one trial.
                drop_p = _exact_regression_p(base_judged, cand_judged)
                if base_always or cand_passed_count == 0 or drop_p <= VERIFY_SCREEN_P:
                    must_pass_regressions.extend(labels)
                else:
                    must_pass_within_noise.extend(labels)

    # A target the baseline failed in most of its trials has to pass in most of the
    # candidate's and clear baseline run-to-run noise; one the baseline passed in most
    # has only to keep passing.
    nothing_to_fix = False
    target_noise_blocked = False
    target_p: float | None = None
    if to_fix:
        _, _, base_fix_rate = _pass_rate(to_fix, base_by_key)
        _, cand_fix_n, cand_fix_rate = _pass_rate(to_fix, cand_by_key)
        base_fix_trials = max(
            (
                len(
                    [
                        o
                        for o in base_by_key[key].trial_outcomes
                        if o in ("passed", "failed")
                    ]
                )
                for key in to_fix
                if key in base_by_key
            ),
            default=0,
        )
        cand_fix_trials = max(
            (
                len(
                    [
                        o
                        for o in cand_by_key[key].trial_outcomes
                        if o in ("passed", "failed")
                    ]
                )
                for key in to_fix
                if key in cand_by_key
            ),
            default=0,
        )
        noise_ok = True
        if req.recheck is None and base_fix_trials >= 2 and cand_fix_trials >= 2:
            target_p, _, _, _, _ = _exact_improvement_p(
                to_fix, base_by_key, cand_by_key
            )
            noise_ok = target_p <= VERIFY_SCREEN_P
        kept_ok = not any(
            _in_most_trials(cand_by_key.get(key)) is False for key in to_keep
        )
        target_ok = (
            cand_fix_n > 0 and cand_fix_rate > base_fix_rate and kept_ok and noise_ok
        )
        target_noise_blocked = (
            cand_fix_n > 0
            and cand_fix_rate > base_fix_rate
            and kept_ok
            and not noise_ok
        )
    else:
        # Every target passed in most baseline trials. A baseline with no failing
        # scenario (a regression check) or a re-check only has to hold them; any
        # other has nothing a change could fix.
        nothing_to_fix = req.recheck is None and has_target_failures
        target_ok = (
            not nothing_to_fix and cand_t_n > 0 and cand_target_rate >= base_target_rate
        )
    held_ok = (
        cand_held_rate >= base_held_rate if held_back_pass_rate is not None else True
    )
    must_pass_ok = not must_pass_regressions

    repeat_keys = held_keys or target_eval_keys
    cand_repeat_rates = _repeat_pass_rates(repeat_keys, cand_by_key)
    base_repeat_rates = _repeat_pass_rates(repeat_keys, base_by_key)
    base_repeat_judged = [
        o
        for key in repeat_keys
        if (row := base_by_key.get(key)) is not None
        for o in row.trial_outcomes
        if o in ("passed", "failed")
    ]
    cand_repeat_judged = [
        o
        for key in repeat_keys
        if (row := cand_by_key.get(key)) is not None
        for o in row.trial_outcomes
        if o in ("passed", "failed")
    ]
    repeat_p: float | None = None
    repeat_dropped = False
    if base_repeat_judged and cand_repeat_judged:
        repeat_p = _exact_regression_p(base_repeat_judged, cand_repeat_judged)
        repeat_dropped = repeat_p <= VERIFY_SCREEN_P
    repeats_ok = not repeat_dropped
    cand_rep_str = ", ".join(f"{round(r * 100)}%" for r in cand_repeat_rates) or "n/a"
    base_rep_str = ", ".join(f"{round(r * 100)}%" for r in base_repeat_rates) or "n/a"
    repeats_detail = (
        f"candidate repeats {cand_rep_str}, baseline repeats {base_rep_str}"
    )
    if repeat_p is not None:
        repeats_detail = f"{repeats_detail}; p = {repeat_p:.3f}"

    read_spans = req.observes_models or req.meters_agent_cost
    base_metrics = _collect_run_span_metrics(source_run, read_spans=read_spans)
    cand_metrics = _collect_run_span_metrics(check_run, read_spans=read_spans)
    ceilings_tier = _ceilings_tier(req, base_metrics, cand_metrics)
    model_lock_tier = _model_lock_tier(req, base_metrics, cand_metrics)
    ceilings_ok = ceilings_tier.status != "failed"
    model_lock_ok = model_lock_tier.status != "failed"

    accepted = (
        must_pass_ok
        and held_ok
        and target_ok
        and repeats_ok
        and ceilings_ok
        and model_lock_ok
    )

    target_detail = (
        f"{cand_t_pass}/{cand_t_n} passed (baseline {base_t_pass}/{base_t_n})"
    )
    if target_p is not None:
        target_detail = f"{target_detail}; p = {target_p:.3f}"

    if must_pass_ok and must_pass_within_noise:
        must_pass_detail = (
            f"0 regressions ({len(must_pass_within_noise)} within baseline noise)"
        )
    elif must_pass_ok:
        must_pass_detail = "0 regressions"
    else:
        must_pass_detail = f"{len(must_pass_regressions)} regression(s)"

    tiers: list[VerdictTier] = [
        VerdictTier(
            name="target",
            status="passed" if target_ok else "failed",
            detail=target_detail,
        ),
    ]
    if held_keys:
        tiers.append(
            VerdictTier(
                name="held-back",
                status="passed" if held_ok else "failed",
                detail=f"{cand_h_pass}/{cand_h_n} passed (baseline {base_h_pass}/{base_h_n})",
            )
        )
    tiers.extend(
        [
            VerdictTier(
                name="must-pass",
                status="passed" if must_pass_ok else "failed",
                detail=must_pass_detail,
            ),
            VerdictTier(
                name="repeats",
                status="failed" if repeat_dropped else "passed",
                detail=repeats_detail,
            ),
            ceilings_tier,
            model_lock_tier,
        ]
    )

    if accepted:
        reason = "Improved or held target and held-back pass rates with zero must-pass regressions."
    else:
        reasons = []
        if nothing_to_fix:
            reasons.append("every target already passed in most baseline trials")
        elif target_noise_blocked:
            reasons.append("target gain did not clear baseline run-to-run variation")
        elif not target_ok:
            reasons.append("target pass rate did not improve")
        if not held_ok:
            reasons.append("held-back pass rate regressed")
        if not must_pass_ok:
            reasons.append(f"{len(must_pass_regressions)} must-pass regression(s)")
        if repeat_dropped:
            reasons.append("candidate repeat pass rate dropped below baseline")
        if not ceilings_ok:
            reasons.append("latency or cost ceiling exceeded")
        if not model_lock_ok:
            reasons.append("model lock broken")
        reason = "; ".join(reasons)

    verdict = CandidateVerdict(
        accepted=accepted,
        reason=reason,
        target_pass_rate=target_pass_rate,
        held_back_pass_rate=held_back_pass_rate,
        must_pass_regressions=must_pass_regressions,
        must_pass_within_noise=must_pass_within_noise,
        tiers=tiers,
    )
    version_num = candidate.agent_version.version_number
    if req.recheck is not None:
        target_label = (
            f"v{req.recheck.target_version_number}"
            if req.recheck.target_version_number is not None
            else "the current version"
        )
        summary = (
            f"Re-checked on {target_label}: target {round(base_target_rate * 100)}% →"
            f" {round(cand_target_rate * 100)}% with no must-pass regressions."
            if accepted
            else f"Re-check on {target_label} did not pass: {reason}."
        )
    else:
        summary = (
            f"Verified v{version_num}: target {round(base_target_rate * 100)}% →"
            f" {round(cand_target_rate * 100)}% with no must-pass regressions."
            if accepted
            else f"v{version_num} did not pass verification: {reason}."
        )
    ending = "ready" if accepted else "no_improvement"
    now = timezone.now()
    with transaction.atomic():
        locked = AgentFixRun.no_workspace_objects.select_for_update().get(id=fix_run.id)
        if locked.state not in AgentFixRun.ACTIVE_STATES:
            return True
        if locked.state == AgentFixRun.State.STOPPING:
            locked.state = AgentFixRun.State.STOPPED
            locked.finished_at = now
            locked.save(update_fields=["state", "finished_at", "updated_at"])
            schedule_epoch_update(locked, event="state_changed")
            transaction.on_commit(lambda: notify_fix_run_completed(locked.id))
            return True
        candidate.verdict = verdict.model_dump(mode="json")
        candidate.outcome = (
            CandidateOutcome.WINNER.value
            if accepted
            else CandidateOutcome.REJECTED.value
        )
        candidate.save(update_fields=["verdict", "outcome", "updated_at"])
        locked.state = (
            AgentFixRun.State.READY if accepted else AgentFixRun.State.NO_IMPROVEMENT
        )
        locked.stage = "done"
        locked.step = FixStep.DONE.value
        locked.report = {
            "ending": ending,
            "summary": summary,
            "winner_candidate_id": str(candidate.id) if accepted else None,
            "flaky_protected": [],
        }
        locked.finished_at = now
        locked.save(
            update_fields=[
                "state",
                "stage",
                "step",
                "report",
                "finished_at",
                "updated_at",
            ]
        )
        from simulate.services.live_view_flag import live_view_enabled

        if live_view_enabled(org=getattr(locked, "organization_id", None)):
            from simulate.selectors.live_epoch import (
                invalidate_live_snapshots_for_fix_run,
            )

            invalidate_live_snapshots_for_fix_run(locked.id)
        schedule_epoch_update(locked, event="state_changed")
    notify_fix_run_completed(fix_run.id)
    logger.info(
        "agent_fix_verify_finished",
        fix_run=str(fix_run.id),
        accepted=accepted,
        target_pass_rate=target_pass_rate,
        held_back_pass_rate=held_back_pass_rate,
        regressions=len(must_pass_regressions),
    )
    return True


def _dispatch_check_run(run: HostedHarnessJob) -> None:
    """Start the verification check run's gateway workflow; fail immediately if scheduling fails."""

    retry = run.payload["retry"]
    try:
        start_hosted_harness_gateway_workflow(
            str(run.id),
            public_base_url(),
            retry["max_infrastructure_attempts"],
            retry["initial_backoff_seconds"],
            retry["max_backoff_seconds"],
        )
    except HostedHarnessError as exc:
        fail_unscheduled_run(run, exc.message, code=exc.code)
    except Exception:
        logger.exception("agent_fix_verify_dispatch_failed", run=str(run.id))
        fail_unscheduled_run(run, "the verification check run could not be scheduled")
