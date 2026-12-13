"""Run cost estimation and read models (header summary + Cost drawer breakdown).

All list-rate pricing stays in ``simulate.services.harness_usage`` behind ``is_oss()``;
this selector projects those figures into API-ready dictionaries without inventing numbers
or swallowing pricing failures as zeros.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Sequence
from decimal import Decimal
from functools import reduce
from operator import or_
from typing import Any
from uuid import UUID

from django.db.models import Count, Q
from django.utils.dateparse import parse_datetime

from simulate.models import (
    CallExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    TestExecution,
)
from simulate.selectors.run_resume import (
    job_has_usage_refusal,
    job_stopped_by_usage_limit,
    native_has_usage_refusal,
    native_stopped_by_usage_limit,
)
from simulate.services.harness_usage import (
    NATIVE_RUN_BUDGET_KEY,
    _is_run_job,
    credits_decimal,
    credits_of,
    dimension_unit_usd,
    harness_consumption,
    is_billable_receipt,
    is_cloud_billing_active,
    native_sim_usd,
    provisional_sim_usd,
    provisional_sim_usd_batch,
    sandbox_compute_usd,
    workspace_max_run_credits,
)
from simulate.services.hosted_harness import (
    PLATFORM_FAILURE_DOMAINS,
    _resolve_scenario_modality,
    current_receipt_filter,
    current_run_receipts,
)
from simulate.services.regrade_snapshot import (
    GRADING_SNAPSHOT_KEY,
    build_grading_snapshot,
)

logger = logging.getLogger(__name__)

MIN_BASIS_CALLS = 5
MAX_BASIS_RUNS = 5
_CANDIDATE_SCAN_LIMIT = 50
_TERMINAL_STATES = frozenset(
    {
        HostedHarnessJob.State.COMPLETED,
        HostedHarnessJob.State.FAILED,
        HostedHarnessJob.State.CANCELED,
    }
)
_SETTLED_EXECUTION_STATUSES = frozenset(
    {
        TestExecution.ExecutionStatus.COMPLETED,
        TestExecution.ExecutionStatus.FAILED,
        TestExecution.ExecutionStatus.CANCELLED,
    }
)

# Verified billing items not gated by the per-run credit limit in v1:
# - error_localizer: emits BillingEventType.ERROR_LOCALIZER asynchronously outside on_billed.
# - eval_only_reruns: re-grading / Add evals accrue into fix_eval_cost_usd without a gate.
# (CSAT runs AgentEvaluator directly without emitting ee.usage events, so it is not listed.)
UNCOUNTED_ITEMS: tuple[str, ...] = ("error_localizer", "eval_only_reruns")


def _unavailable_estimate(reason: str, *, max_allowed: int | None) -> dict[str, Any]:
    return {
        "available": False,
        "reason": reason,
        "low": None,
        "high": None,
        "per_call_low": None,
        "per_call_high": None,
        "basis_runs": 0,
        "assumptions": [],
        "max_allowed": max_allowed,
    }


def estimate_run(
    environment: HostedHarnessJob, *, calls: int, voice: bool
) -> dict[str, Any]:
    """Estimate credit cost for ``calls`` calls of ``environment`` from its own finalized
    history, or return an honest unavailable state with a closed reason."""
    if not is_cloud_billing_active():
        return _unavailable_estimate("billing_off", max_allowed=None)

    max_allowed = workspace_max_run_credits(environment.workspace_id)
    dimension = "voice_sim_minutes" if voice else "text_sim_tokens"
    env_org_id = (
        str(environment.organization_id)
        if getattr(environment, "organization_id", None)
        else None
    )
    try:
        unit_usd = dimension_unit_usd(dimension, org_id=env_org_id)
    except Exception:
        logger.exception(
            "run_estimate_price_lookup_failed environment_id=%s dimension=%s",
            environment.id,
            dimension,
        )
        return _unavailable_estimate("no_price", max_allowed=max_allowed)
    if unit_usd <= 0:
        return _unavailable_estimate("no_price", max_allowed=max_allowed)

    candidates = list(
        HostedHarnessJob.no_workspace_objects.filter(
            environment_id=environment.id,
            cost_final_at__isnull=False,
            fix_run__isnull=True,
            verify_of__isnull=True,
            fix_cost_usd__isnull=False,
        )
        .select_related("test_execution")
        .order_by("-cost_final_at")[:_CANDIDATE_SCAN_LIMIT]
    )
    if not candidates:
        return _unavailable_estimate("no_history", max_allowed=max_allowed)

    if environment.run_test_id and environment.run_test is not None:
        current_snapshot = build_grading_snapshot(environment.run_test)
        current_eval_keys = set((current_snapshot.get("eval_hashes") or {}).keys())
        current_tool_eval = bool(current_snapshot.get("enable_tool_evaluation", False))
    else:
        current_eval_keys = set()
        current_tool_eval = False

    candidate_ids = [run.id for run in candidates]
    billable_counts: dict[Any, int] = defaultdict(int)
    for (
        job_id,
        r_status,
        call_obj,
        failure_domain,
    ) in HostedHarnessReceipt.no_workspace_objects.filter(
        job_id__in=candidate_ids
    ).values_list("job_id", "status", "body__call", "body__failure__domain"):
        if is_billable_receipt(r_status, call_obj, failure_domain):
            billable_counts[job_id] += 1

    per_call_averages: list[float] = []
    missing_eval_snapshot = False
    for run in candidates:
        billable = billable_counts.get(run.id, 0)
        if billable < MIN_BASIS_CALLS:
            continue
        past_snapshot = (
            (run.test_execution.execution_metadata or {}).get(GRADING_SNAPSHOT_KEY)
            if run.test_execution is not None
            else None
        )
        if isinstance(past_snapshot, dict) and "eval_hashes" in past_snapshot:
            past_eval_keys = set((past_snapshot.get("eval_hashes") or {}).keys())
            past_tool_eval = bool(past_snapshot.get("enable_tool_evaluation", False))
            if (
                past_eval_keys != current_eval_keys
                or past_tool_eval != current_tool_eval
            ):
                continue
        else:
            missing_eval_snapshot = True

        total_usd = (run.fix_cost_usd or Decimal(0)) + (
            run.fix_eval_cost_usd or Decimal(0)
        )
        per_call_averages.append(credits_of(total_usd) / billable)
        if len(per_call_averages) >= MAX_BASIS_RUNS:
            break

    if not per_call_averages:
        return _unavailable_estimate("no_history", max_allowed=max_allowed)

    basis_count = len(per_call_averages)
    min_per_call = min(per_call_averages)
    max_per_call = max(per_call_averages)
    call_count = max(0, int(calls))
    run_word = "run" if basis_count == 1 else "runs"
    assumptions = [
        (
            f"From {basis_count} earlier {run_word} of this environment at standard rates "
            f"(lowest and highest per-call average of the last {basis_count} {run_word})."
        ),
        "Your agent's own model and voice-platform minutes aren't included.",
    ]
    if missing_eval_snapshot:
        assumptions.append("Evaluations may have changed since.")

    return {
        "available": True,
        "reason": None,
        "low": round(call_count * min_per_call, 2),
        "high": round(call_count * max_per_call, 2),
        "per_call_low": round(min_per_call, 4),
        "per_call_high": round(max_per_call, 4),
        "basis_runs": basis_count,
        "assumptions": assumptions,
        "max_allowed": max_allowed,
    }


def _receipt_waiver_counts(job: HostedHarnessJob) -> tuple[int, int]:
    """Return ``(not_started_count, platform_failure_count)`` for current run receipts."""
    not_started = 0
    platform_failure = 0
    rows = current_run_receipts(job).values_list(
        "body__failure__domain", "body__failure__code"
    )
    for domain, code in rows:
        if code == "usage_exhausted":
            not_started += 1
        elif domain in PLATFORM_FAILURE_DOMAINS:
            platform_failure += 1
    return not_started, platform_failure


def _not_started_count(job: HostedHarnessJob) -> int:
    """Count unstarted calls refused by the usage gate in the current attempt cycle.

    Skips querying receipts when no usage refusal is recorded on the job.
    """
    if not job_has_usage_refusal(job):
        return 0
    return (
        current_run_receipts(job).filter(body__failure__code="usage_exhausted").count()
    )


def _hosted_job_cost(
    job: HostedHarnessJob,
    *,
    include_detail: bool,
    consumption: dict[str, Any] | None = None,
    not_started_override: int | None = None,
    sim_usd_override: Decimal | None = None,
    pricing_error_override: bool = False,
) -> dict[str, Any]:
    if job.state not in _TERMINAL_STATES:
        state = "running"
    elif job.cost_final_at is not None:
        state = "final"
    else:
        state = "provisional"

    stopped_by = job_stopped_by_usage_limit(job)
    if include_detail:
        not_started, platform_failure = _receipt_waiver_counts(job)
    else:
        not_started = (
            not_started_override
            if not_started_override is not None
            else _not_started_count(job)
        )
        platform_failure = 0

    if not is_cloud_billing_active():
        result: dict[str, Any] = {
            "credits": None,
            "basis": "list_rate",
            "state": state,
            "max_credits": job.max_credits,
            "limit_reached_at": job.limit_reached_at,
            "stopped_by": stopped_by,
            "not_started": not_started,
            "final_credits": None,
            "cost_final_at": job.cost_final_at,
            "cost_adjusted_at": job.cost_adjusted_at,
            "late_usage_credits": None,
            "reason": "billing_off",
        }
        if include_detail:
            result["by_action"] = []
            result["not_in_total"] = [
                {"item": "not_started", "count": not_started},
                {"item": "platform_failure", "count": platform_failure},
            ]
            result["uncounted"] = list(UNCOUNTED_ITEMS)
        return result

    eval_usd = (job.fix_eval_cost_usd or Decimal(0)).quantize(Decimal("0.0001"))
    sim_usd: Decimal | None = None
    usage_quantities: dict[str, Decimal] | None = None
    pricing_error = pricing_error_override

    if state == "final":
        sim_usd = (job.fix_cost_usd or Decimal(0)).quantize(Decimal("0.0001"))
        if include_detail:
            used = (
                consumption
                if consumption is not None
                else (harness_consumption(job) or {})
            )
            usage_quantities = {
                "text_sim_tokens": Decimal(str(used.get("text_sim_tokens") or 0)),
                "voice_sim_minutes": Decimal(str(used.get("voice_sim_minutes") or 0)),
            }
    elif not pricing_error:
        if sim_usd_override is not None:
            sim_usd = sim_usd_override
        else:
            try:
                sim_usd, usage_quantities = provisional_sim_usd(job)
            except Exception:
                logger.exception("run_cost_read_pricing_failed job_id=%s", job.id)
                pricing_error = True

    if pricing_error or sim_usd is None:
        result = {
            "credits": None,
            "basis": "list_rate",
            "state": state,
            "max_credits": job.max_credits,
            "limit_reached_at": job.limit_reached_at,
            "stopped_by": stopped_by,
            "not_started": not_started,
            "final_credits": None,
            "cost_final_at": job.cost_final_at,
            "cost_adjusted_at": job.cost_adjusted_at,
            "late_usage_credits": None,
            "reason": "pricing_unavailable",
        }
        if include_detail:
            result["by_action"] = []
            result["not_in_total"] = [
                {"item": "not_started", "count": not_started},
                {"item": "platform_failure", "count": platform_failure},
            ]
            result["uncounted"] = list(UNCOUNTED_ITEMS)
        return result

    sim_credits_dec = credits_decimal(sim_usd)
    eval_credits_dec = credits_decimal(eval_usd)
    total_credits_dec = sim_credits_dec + eval_credits_dec
    total_credits = float(total_credits_dec)

    final_credits: float | None = None
    late_usage_credits: float | None = None
    if state == "final":
        if job.final_usd is not None:
            final_credits_dec = credits_decimal(job.final_usd)
            final_credits = float(final_credits_dec)
            if job.cost_adjusted_at is not None:
                delta_dec = total_credits_dec - final_credits_dec
                if delta_dec != Decimal(0):
                    late_usage_credits = float(delta_dec)
        else:
            final_credits = total_credits

    result = {
        "credits": total_credits,
        "basis": "list_rate",
        "state": state,
        "max_credits": job.max_credits,
        "limit_reached_at": job.limit_reached_at,
        "stopped_by": stopped_by,
        "not_started": not_started,
        "final_credits": final_credits,
        "cost_final_at": job.cost_final_at,
        "cost_adjusted_at": job.cost_adjusted_at,
        "late_usage_credits": late_usage_credits,
        "reason": None,
    }
    if include_detail:
        quantities = usage_quantities or {
            "text_sim_tokens": Decimal(0),
            "voice_sim_minutes": Decimal(0),
        }
        is_voice = (
            quantities["voice_sim_minutes"] > 0
            or _resolve_scenario_modality(job, {}) == "voice"
        )
        dimension = "voice_sim_minutes" if is_voice else "text_sim_tokens"
        unit = "minutes" if is_voice else "tokens"
        quantity = float(
            quantities["voice_sim_minutes"]
            if is_voice
            else quantities["text_sim_tokens"]
        )
        job_org_id = (
            str(job.organization_id) if getattr(job, "organization_id", None) else None
        )
        try:
            rate_credits: float | None = float(
                dimension_unit_usd(dimension, org_id=job_org_id) * Decimal("100")
            )
        except Exception:
            logger.exception(
                "run_cost_rate_lookup_failed job_id=%s dimension=%s",
                job.id,
                dimension,
            )
            rate_credits = None
        try:
            sbx_usd, sbx_usage = sandbox_compute_usd(job, org_id=job_org_id)
            sbx_credits_dec = credits_decimal(sbx_usd)
            sbx_vcpu_rate_credits: float | None = float(
                dimension_unit_usd("sandbox_vcpu_hours", org_id=job_org_id)
                * Decimal("100")
            )
        except Exception:
            logger.exception("run_cost_sandbox_rate_lookup_failed job_id=%s", job.id)
            sbx_credits_dec = Decimal("0.00")
            sbx_usage = {"sandbox_vcpu_hours": Decimal("0")}
            sbx_vcpu_rate_credits = None
        has_sandbox_compute = (
            sbx_credits_dec > 0
            or (sbx_usage.get("sandbox_vcpu_hours") or 0) > 0
            or (sbx_usage.get("sandbox_ram_gib_hours") or 0) > 0
        )
        # Only split sandbox compute out of simulation credits when the job's
        # stored/computed simulation total actually covers it (preserves exact
        # sum(by_action) == total_credits for older finalized snapshots).
        include_sandbox_row = has_sandbox_compute and (
            state != "final" or sim_credits_dec >= sbx_credits_dec
        )
        sim_only_credits_dec = (
            max(Decimal("0.00"), sim_credits_dec - sbx_credits_dec)
            if include_sandbox_row
            else sim_credits_dec
        )
        by_action: list[dict[str, Any]] = [
            {
                "action": "simulation",
                "quantity": quantity,
                "unit": unit,
                "rate_credits": rate_credits,
                "credits": float(sim_only_credits_dec),
            },
        ]
        if include_sandbox_row:
            sbx_ram_hours = Decimal(str(sbx_usage.get("sandbox_ram_gib_hours") or 0))
            by_action.append(
                {
                    "action": "sandbox compute",
                    "quantity": float(sbx_usage.get("sandbox_vcpu_hours") or 0),
                    "unit": "vcpu_hours",
                    # Combined vCPU + RAM compute row has no single unit rate when RAM > 0.
                    "rate_credits": (
                        None if sbx_ram_hours > 0 else sbx_vcpu_rate_credits
                    ),
                    "credits": float(sbx_credits_dec),
                }
            )
        by_action.append(
            {
                "action": "evaluations",
                "quantity": None,
                "unit": None,
                "rate_credits": None,
                "credits": float(eval_credits_dec),
            }
        )
        result["by_action"] = by_action
        result["not_in_total"] = [
            {"item": "not_started", "count": not_started},
            {"item": "platform_failure", "count": platform_failure},
        ]
        result["uncounted"] = list(UNCOUNTED_ITEMS)
    return result


def _native_execution_cost(
    execution: TestExecution,
    *,
    not_started_override: int | None = None,
) -> dict[str, Any] | None:
    budget = (execution.execution_metadata or {}).get(NATIVE_RUN_BUDGET_KEY)
    if not isinstance(budget, dict):
        return None
    cost_final_at = (
        parse_datetime(budget["cost_final_at"])
        if isinstance(budget.get("cost_final_at"), str)
        else None
    )
    cost_adjusted_at = (
        parse_datetime(budget["cost_adjusted_at"])
        if isinstance(budget.get("cost_adjusted_at"), str)
        else None
    )
    limit_reached_at = (
        parse_datetime(budget["limit_reached_at"])
        if isinstance(budget.get("limit_reached_at"), str)
        else None
    )
    if execution.status not in _SETTLED_EXECUTION_STATUSES:
        state = "running"
    elif cost_final_at is not None:
        state = "final"
    else:
        state = "provisional"

    stopped_by = native_stopped_by_usage_limit(execution)
    if not_started_override is not None:
        not_started = not_started_override
    elif not native_has_usage_refusal(execution):
        not_started = 0
    else:
        not_started = CallExecution.no_workspace_objects.filter(
            test_execution=execution,
            deleted=False,
            call_metadata__failure_code="usage_exhausted",
        ).count()
    max_credits = budget.get("max_credits")

    if not is_cloud_billing_active():
        return {
            "credits": None,
            "basis": "list_rate",
            "state": state,
            "max_credits": max_credits,
            "limit_reached_at": limit_reached_at,
            "stopped_by": stopped_by,
            "not_started": not_started,
            "final_credits": None,
            "cost_final_at": cost_final_at,
            "cost_adjusted_at": cost_adjusted_at,
            "late_usage_credits": None,
            "reason": "billing_off",
        }

    eval_usd = Decimal(str(budget.get("eval_cost_usd") or "0")).quantize(
        Decimal("0.0001")
    )
    if state == "final" and budget.get("sim_cost_usd") is not None:
        sim_usd: Decimal | None = Decimal(str(budget["sim_cost_usd"])).quantize(
            Decimal("0.0001")
        )
    else:
        exec_org_id = None
        if getattr(execution, "run_test_id", None) and getattr(
            execution, "run_test", None
        ):
            raw_org = getattr(execution.run_test, "organization_id", None)
            if raw_org:
                exec_org_id = str(raw_org)
        if exec_org_id is None and getattr(execution, "agent_definition_id", None):
            raw_org = getattr(execution.agent_definition, "organization_id", None)
            if raw_org:
                exec_org_id = str(raw_org)
        try:
            sim_usd, _ = native_sim_usd(execution.id, org_id=exec_org_id)
        except Exception:
            logger.exception(
                "native_run_cost_read_pricing_failed test_execution_id=%s",
                execution.id,
            )
            return {
                "credits": None,
                "basis": "list_rate",
                "state": state,
                "max_credits": max_credits,
                "limit_reached_at": limit_reached_at,
                "stopped_by": stopped_by,
                "not_started": not_started,
                "final_credits": None,
                "cost_final_at": cost_final_at,
                "cost_adjusted_at": cost_adjusted_at,
                "late_usage_credits": None,
                "reason": "pricing_unavailable",
            }

    sim_credits_dec = credits_decimal(sim_usd)
    eval_credits_dec = credits_decimal(eval_usd)
    total_credits_dec = sim_credits_dec + eval_credits_dec
    total_credits = float(total_credits_dec)

    final_credits: float | None = None
    late_usage_credits: float | None = None
    if state == "final":
        if budget.get("final_usd") is not None:
            final_credits_dec = credits_decimal(Decimal(str(budget["final_usd"])))
            final_credits = float(final_credits_dec)
            if cost_adjusted_at is not None:
                delta_dec = total_credits_dec - final_credits_dec
                if delta_dec != Decimal(0):
                    late_usage_credits = float(delta_dec)
        else:
            final_credits = total_credits

    return {
        "credits": total_credits,
        "basis": "list_rate",
        "state": state,
        "max_credits": max_credits,
        "limit_reached_at": limit_reached_at,
        "stopped_by": stopped_by,
        "not_started": not_started,
        "final_credits": final_credits,
        "cost_final_at": cost_final_at,
        "cost_adjusted_at": cost_adjusted_at,
        "late_usage_credits": late_usage_credits,
        "reason": None,
    }


def run_cost_summary(
    execution: TestExecution, job: HostedHarnessJob | None = None
) -> dict[str, Any] | None:
    """Header cost summary for a run (`execution.cost` on v3 calls read)."""
    if job is not None and _is_run_job(job):
        return _hosted_job_cost(job, include_detail=False)
    return _native_execution_cost(execution)


def run_cost_summaries(
    executions: Sequence[TestExecution],
) -> dict[UUID, dict[str, Any] | None]:
    """Batched header cost summaries for many runs without per-run queries."""
    if not executions:
        return {}
    hosted_pairs: list[tuple[TestExecution, HostedHarnessJob]] = []
    native_runs: list[TestExecution] = []
    for execution in executions:
        job = getattr(execution, "hosted_harness_job", None)
        if job is not None and _is_run_job(job):
            hosted_pairs.append((execution, job))
        else:
            native_runs.append(execution)

    hosted_not_started: dict[UUID, int] = {}
    refused_jobs = [job for _, job in hosted_pairs if job_has_usage_refusal(job)]
    if refused_jobs:
        scope = reduce(
            or_,
            (Q(job_id=job.id) & current_receipt_filter(job) for job in refused_jobs),
        )
        rows = (
            HostedHarnessReceipt.no_workspace_objects.filter(
                scope, body__failure__code="usage_exhausted"
            )
            .values("job_id")
            .annotate(total=Count("id"))
        )
        hosted_not_started = {row["job_id"]: int(row["total"]) for row in rows}

    provisional_usd_by_job: dict[UUID, Decimal] = {}
    batch_pricing_error = False
    if is_cloud_billing_active():
        provisional_jobs = [
            job
            for _, job in hosted_pairs
            if job.state not in _TERMINAL_STATES or job.cost_final_at is None
        ]
        if provisional_jobs:
            try:
                priced = provisional_sim_usd_batch(provisional_jobs)
                provisional_usd_by_job = {
                    job_id: usd for job_id, (usd, _usage) in priced.items()
                }
            except Exception:
                logger.exception(
                    "run_cost_batch_read_pricing_failed job_count=%s",
                    len(provisional_jobs),
                )
                batch_pricing_error = True

    native_not_started: dict[UUID, int] = {}
    refused_native_ids = [
        execution.id
        for execution in native_runs
        if isinstance(
            (execution.execution_metadata or {}).get(NATIVE_RUN_BUDGET_KEY), dict
        )
        and native_has_usage_refusal(execution)
    ]
    if refused_native_ids:
        call_rows = (
            CallExecution.no_workspace_objects.filter(
                test_execution_id__in=refused_native_ids,
                deleted=False,
                call_metadata__failure_code="usage_exhausted",
            )
            .values("test_execution_id")
            .annotate(total=Count("id"))
        )
        native_not_started = {
            row["test_execution_id"]: int(row["total"]) for row in call_rows
        }

    out: dict[UUID, dict[str, Any] | None] = {}
    for execution, job in hosted_pairs:
        is_provisional = job.state not in _TERMINAL_STATES or job.cost_final_at is None
        out[execution.id] = _hosted_job_cost(
            job,
            include_detail=False,
            not_started_override=hosted_not_started.get(job.id, 0),
            sim_usd_override=(
                provisional_usd_by_job.get(job.id)
                if is_provisional and not batch_pricing_error
                else None
            ),
            pricing_error_override=is_provisional and batch_pricing_error,
        )
    for execution in native_runs:
        out[execution.id] = _native_execution_cost(
            execution,
            not_started_override=native_not_started.get(execution.id, 0),
        )
    return out


def run_cost_detail(
    job: HostedHarnessJob, *, consumption: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    """Full Cost drawer payload for a hosted run (`cost` on harness-jobs read)."""
    if not _is_run_job(job):
        return None
    return _hosted_job_cost(job, include_detail=True, consumption=consumption)
