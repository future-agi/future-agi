"""Idempotent 500-row keyset-batched rescaling of legacy $0.01 Simulate caps to $1.00 (OME-1975)."""

from __future__ import annotations

from decimal import ROUND_UP, Decimal
from typing import Any

from django.db import transaction

BATCH_SIZE = 500
_MIN_CAP = Decimal("0.01")
_HUNDRED = Decimal("100")
# Tag on a native run budget whose caps are stored in $1.00 credits.
RUN_BUDGET_UNIT_USD = "usd_1"


def rescale_legacy_cent_cap(raw_value: Any) -> Decimal | None:
    """Convert a legacy $0.01-unit credit cap to $1.00 dollar-credit units (round UP, floor 0.01)."""
    if raw_value is None:
        return None
    dec = Decimal(str(raw_value))
    if dec <= Decimal("0"):
        return _MIN_CAP
    scaled = (dec / _HUNDRED).quantize(_MIN_CAP, rounding=ROUND_UP)
    return max(_MIN_CAP, scaled)


def effective_dollar_cap(raw_value: Any, *, migrated: bool = True) -> Decimal | None:
    """Return cap in $1.00 units; transparently converts legacy unmigrated rows on read."""
    if raw_value is None:
        return None
    if migrated:
        return Decimal(str(raw_value))
    return rescale_legacy_cent_cap(raw_value)


def job_dollar_cap(job: Any) -> Decimal | None:
    """A hosted run's credit cap in $1.00 units.

    A row an older build wrote, or one the cap migrator has not reached yet, still
    holds $0.01 credits; read it converted so the cap keeps its dollar meaning.
    """
    return effective_dollar_cap(
        getattr(job, "max_credits", None),
        migrated=bool(getattr(job, "credit_unit_migrated", True)),
    )


def migrate_stored_simulate_credit_caps(
    *, batch_size: int = BATCH_SIZE
) -> dict[str, int]:
    """Rescale all unmigrated SimulationRunPolicy, HostedHarnessJob, and legacy
    TestExecution run_budget caps in bounded keyset batches. Safe & idempotent."""
    from simulate.models import HostedHarnessJob, SimulationRunPolicy, TestExecution

    updated_policies = 0
    last_policy_id: Any = None
    while True:
        policy_qs = SimulationRunPolicy.objects.filter(
            credit_unit_migrated=False
        ).order_by("id")
        if last_policy_id is not None:
            policy_qs = policy_qs.filter(id__gt=last_policy_id)
        policy_batch = list(policy_qs[:batch_size])
        if not policy_batch:
            break
        last_policy_id = policy_batch[-1].id
        with transaction.atomic():
            for pol in policy_batch:
                if pol.max_run_credits is not None:
                    pol.max_run_credits = rescale_legacy_cent_cap(pol.max_run_credits)
                pol.credit_unit_migrated = True
            SimulationRunPolicy.objects.bulk_update(
                policy_batch, ["max_run_credits", "credit_unit_migrated"]
            )
            updated_policies += len(policy_batch)

    updated_jobs = 0
    last_job_id: Any = None
    while True:
        job_qs = HostedHarnessJob.objects.filter(credit_unit_migrated=False).order_by(
            "id"
        )
        if last_job_id is not None:
            job_qs = job_qs.filter(id__gt=last_job_id)
        job_batch = list(job_qs[:batch_size])
        if not job_batch:
            break
        last_job_id = job_batch[-1].id
        with transaction.atomic():
            for job in job_batch:
                if job.max_credits is not None:
                    job.max_credits = rescale_legacy_cent_cap(job.max_credits)
                job.credit_unit_migrated = True
            HostedHarnessJob.objects.bulk_update(
                job_batch, ["max_credits", "credit_unit_migrated"]
            )
            updated_jobs += len(job_batch)

    updated_executions = 0
    last_exec_id: Any = None
    while True:
        exec_qs = (
            TestExecution.no_workspace_objects.filter(
                execution_metadata__has_key="run_budget"
            )
            .exclude(execution_metadata__run_budget__unit=RUN_BUDGET_UNIT_USD)
            .order_by("id")
        )
        if last_exec_id is not None:
            exec_qs = exec_qs.filter(id__gt=last_exec_id)
        exec_batch = list(exec_qs[:batch_size])
        if not exec_batch:
            break
        last_exec_id = exec_batch[-1].id
        exec_updates: list[TestExecution] = []
        for ex in exec_batch:
            meta = dict(ex.execution_metadata or {})
            rb = meta.get("run_budget")
            if not isinstance(rb, dict) or rb.get("unit") == RUN_BUDGET_UNIT_USD:
                continue
            rb = dict(rb)
            if rb.get("max_credits") is not None:
                scaled = rescale_legacy_cent_cap(rb["max_credits"])
                if scaled is not None:
                    rb["max_credits"] = (
                        int(scaled)
                        if scaled == scaled.to_integral_value()
                        else float(scaled)
                    )
            rb["unit"] = RUN_BUDGET_UNIT_USD
            meta["run_budget"] = rb
            ex.execution_metadata = meta
            exec_updates.append(ex)
        if exec_updates:
            with transaction.atomic():
                TestExecution.no_workspace_objects.bulk_update(
                    exec_updates, ["execution_metadata"]
                )
            updated_executions += len(exec_updates)

    return {
        "policies": updated_policies,
        "jobs": updated_jobs,
        "executions": updated_executions,
    }
