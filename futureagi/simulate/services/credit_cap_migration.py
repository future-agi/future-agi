"""Idempotent 500-row keyset-batched rescaling of legacy $0.01 Simulate caps to $1.00 (OME-1975)."""

from __future__ import annotations

from decimal import ROUND_UP, Decimal
from typing import Any

from django.db import transaction

BATCH_SIZE = 500
_MIN_CAP = Decimal("0.01")
_HUNDRED = Decimal("100")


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


def migrate_stored_simulate_credit_caps(*, batch_size: int = BATCH_SIZE) -> dict[str, int]:
    """Rescale all unmigrated SimulationRunPolicy, HostedHarnessJob, and legacy
    TestExecution run_budget caps in bounded keyset batches. Safe & idempotent."""
    from simulate.models import HostedHarnessJob, SimulationRunPolicy, TestExecution

    updated_policies = 0
    last_id = None
    while True:
        qs = SimulationRunPolicy.objects.filter(credit_unit_migrated=False).order_by("id")
        if last_id is not None:
            qs = qs.filter(id__gt=last_id)
        batch = list(qs[:batch_size])
        if not batch:
            break
        last_id = batch[-1].id
        with transaction.atomic():
            for pol in batch:
                if pol.max_run_credits is not None:
                    pol.max_run_credits = rescale_legacy_cent_cap(pol.max_run_credits)
                pol.credit_unit_migrated = True
            SimulationRunPolicy.objects.bulk_update(
                batch, ["max_run_credits", "credit_unit_migrated"]
            )
            updated_policies += len(batch)

    updated_jobs = 0
    last_id = None
    while True:
        qs = HostedHarnessJob.objects.filter(credit_unit_migrated=False).order_by("id")
        if last_id is not None:
            qs = qs.filter(id__gt=last_id)
        batch = list(qs[:batch_size])
        if not batch:
            break
        last_id = batch[-1].id
        with transaction.atomic():
            for job in batch:
                if job.max_credits is not None:
                    job.max_credits = rescale_legacy_cent_cap(job.max_credits)
                job.credit_unit_migrated = True
            HostedHarnessJob.objects.bulk_update(
                batch, ["max_credits", "credit_unit_migrated"]
            )
            updated_jobs += len(batch)

    updated_executions = 0
    last_id = None
    while True:
        qs = (
            TestExecution.no_workspace_objects.filter(
                execution_metadata__has_key="run_budget"
            )
            .exclude(execution_metadata__run_budget__unit="usd_1")
            .order_by("id")
        )
        if last_id is not None:
            qs = qs.filter(id__gt=last_id)
        batch = list(qs[:batch_size])
        if not batch:
            break
        last_id = batch[-1].id
        to_update = []
        for ex in batch:
            meta = dict(ex.execution_metadata or {})
            rb = meta.get("run_budget")
            if not isinstance(rb, dict) or rb.get("unit") == "usd_1":
                continue
            rb = dict(rb)
            if rb.get("max_credits") is not None:
                scaled = rescale_legacy_cent_cap(rb["max_credits"])
                rb["max_credits"] = int(scaled) if scaled == scaled.to_integral_value() else float(scaled)
            rb["unit"] = "usd_1"
            meta["run_budget"] = rb
            ex.execution_metadata = meta
            to_update.append(ex)
        if to_update:
            with transaction.atomic():
                TestExecution.no_workspace_objects.bulk_update(
                    to_update, ["execution_metadata"]
                )
            updated_executions += len(to_update)

    return {
        "policies": updated_policies,
        "jobs": updated_jobs,
        "executions": updated_executions,
    }
