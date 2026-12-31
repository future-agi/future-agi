"""Store ALK measurements and emit them on the existing billing rails."""

from __future__ import annotations

import functools
import json
import logging
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID, uuid5

from django.conf import settings
from django.contrib.postgres.aggregates import JSONBAgg
from django.core.cache import cache
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.db.models import DecimalField, FloatField, Q, Sum, Value
from django.db.models.expressions import RawSQL
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from simulate.models import (
    AgentDefinition,
    CallExecution,
    HarnessSourceScenarioGeneration,
    HostedHarnessAttempt,
    HostedHarnessBuilderTurnUsage,
    HostedHarnessCleanupReceipt,
    HostedHarnessConversationMessage,
    HostedHarnessJob,
    HostedHarnessReceipt,
    RunTest,
    SimulationRunPolicy,
    TestExecution,
)
from simulate.services.credit_cap_migration import (
    RUN_BUDGET_UNIT_USD,
    job_dollar_cap,
)
from simulate.services.harness_environment import _VOICE_CONNECTORS
from simulate.services.hosted_harness import (
    PLATFORM_FAILURE_DOMAINS,
    HostedHarnessError,
)
from simulate.services.hosted_harness_ingestion import (
    _assert_current_attempt,
    lock_current_attempt,
)
from simulate.services.run_limit_unit import shown_credit_places
from simulate.services.voice_billing import (
    billable_voice_sim_seconds,
    has_verified_system_engine_costs,
    native_voice_provider_cost_from_fields,
    verified_system_engine_cost_micros,
    voice_sim_seconds_to_minutes,
)
from tfc.ee_gating import (
    is_org_from_before_pricing_v2,
    is_oss,
    org_has_simulation_time_free,
    org_uses_v2_first,
)

_ACTIONS = frozenset({"agent_fix", "harness_authoring", "text_call", "voice_call"})
_REPORT_KEY = "usage_reports"
_AUTHORING_REPORT_KEY = "authoring_usage_reports"
NATIVE_RUN_BUDGET_KEY = "run_budget"
_EXCLUDED_FAILURE_DOMAINS = tuple(sorted(PLATFORM_FAILURE_DOMAINS))
_TERMINAL_JOB_STATES = frozenset(
    {
        HostedHarnessJob.State.COMPLETED,
        HostedHarnessJob.State.FAILED,
        HostedHarnessJob.State.CANCELED,
    }
)
_ACTIVE_JOB_STATES = tuple(
    state
    for state in HostedHarnessJob.State.values
    if state not in _TERMINAL_JOB_STATES
)
_SETTLED_EXECUTION_STATUSES = frozenset(
    {
        TestExecution.ExecutionStatus.COMPLETED,
        TestExecution.ExecutionStatus.FAILED,
        TestExecution.ExecutionStatus.CANCELLED,
    }
)

logger = logging.getLogger(__name__)


SIMULATION_CREDIT_USD = Decimal("1.00")
SIMULATION_CREDITS_PER_USD = Decimal("1")


def json_credit_value(value: Any) -> int | float | None:
    """Convert Decimal/numeric credit cap into JSON-safe int or float."""
    if value is None:
        return None
    dec = Decimal(str(value))
    return int(dec) if dec == dec.to_integral_value() else float(dec)


def credits_decimal(usd: Decimal | int | float | None) -> Decimal:
    """Convert US dollars to simulation credits as an exact 2-decimal Decimal (1 credit = $1.00, unified with Pricing V2 and Billing)."""
    quantized_usd = Decimal(str(usd or 0)).quantize(Decimal("0.0001"))
    return (quantized_usd * SIMULATION_CREDITS_PER_USD).quantize(Decimal("0.01"))


def credits_of(usd: Decimal | int | float | None) -> float:
    """Convert US dollars to simulation credits (1 credit = $1.00, unified with Pricing V2 and Billing)."""
    return float(credits_decimal(usd))


def shown_credits(usd: Decimal | int | float | None) -> Decimal:
    """US dollars as the simulation credits an answer shows, rounded for its caller's
    unit. A limit is checked with ``credits_decimal``."""
    quantized_usd = Decimal(str(usd or 0)).quantize(Decimal("0.0001"))
    return (quantized_usd * SIMULATION_CREDITS_PER_USD).quantize(
        Decimal(1).scaleb(-shown_credit_places())
    )


def usd_from_simulation_credits(
    credits: Decimal | int | float | None,
) -> Decimal:
    """Convert simulation credits ($1.00 each, unified with Pricing V2) back to exact US dollars."""
    return (Decimal(str(credits or 0)) * SIMULATION_CREDIT_USD).quantize(
        Decimal("0.0001")
    )


def workspace_max_run_credits(workspace_id: Any) -> Decimal | None:
    """The workspace's configured per-run credit ceiling ($1/credit), or None when unset."""
    if not workspace_id:
        return None
    row = (
        SimulationRunPolicy.no_workspace_objects.filter(workspace_id=workspace_id)
        .values_list("max_run_credits", "credit_unit_migrated")
        .first()
    )
    if not row:
        return None
    from simulate.services.credit_cap_migration import effective_dollar_cap

    return effective_dollar_cap(row[0], migrated=bool(row[1]))


_V2_DIMENSION_ALIASES = {
    "text_sim_tokens": "simulate_text_tokens",
    "voice_sim_minutes": "voice_sim_minutes",
}

_UNIFORM_SIM_PRICING_DIMENSIONS = (
    "rl_environment_model_usd",
    "sandbox_vcpu_hours",
    "sandbox_ram_gib_hours",
)

# Separate per-minute voice simulation pricing is retired under Pricing V2;
# voice simulation follows uniform simulation pricing (sandbox compute + model credits).
_V2_RETIRED_SIM_DIMENSIONS = frozenset({"voice_sim_minutes"})


def _org_uses_v2_pricing(org_id: str | None, *, if_unknown: bool | None = None) -> bool:
    """Return False when Cloud billing confirms ``org_id`` is on a legacy V1 plan.

    Defaults to True only when ``org_id`` is unset or the Cloud billing package
    is absent (OSS mode). Runtime lookup errors propagate so callers fail closed
    rather than misrouting billing; a caller that can ask again later passes
    ``if_unknown``, the answer when the plan cannot be read right now.
    """
    if not org_id:
        return True
    try:
        return org_uses_v2_first(str(org_id))
    except Exception:  # noqa: BLE001 - re-raised unless the caller has an answer for it
        if if_unknown is None:
            raise
        return if_unknown


def _is_new_organization(org_id: str) -> bool:
    """Whether this organization was not there before Pricing V2. Staff can put a new one
    on an older plan, and for a moment its new plan is not noted yet."""
    return not is_org_from_before_pricing_v2(org_id)


def _v2_dimension_unit_usd(dimension: str, org_id: str | None = None) -> Decimal | None:
    """Resolve the Pricing V2 unit rate for a Simulate dimension when the Cloud
    Pricing V2 catalog is installed so per-run caps, provisional holds, and runs
    match the V2 invoice.

    Separate per-minute ``voice_sim_minutes`` pricing is retired under Pricing V2
    and resolves to ``Decimal("0")`` for V2 orgs (never falling back to legacy V1
    tariffs); voice simulation is priced uniformly via active sandbox compute and
    model credits. Legacy V1 paid orgs return ``None`` here so they continue to
    resolve against legacy V1 tariffs without double-charging. An error while the
    org's plan is read propagates: another plan's rate would misstate its spend.
    """
    try:
        from ee.cloud.billing import pricing_v2 as pv2
    except ImportError:
        return None

    if org_id and not _org_uses_v2_pricing(org_id):
        return None

    catalog_error = getattr(pv2, "CatalogError", None)
    load_errors: tuple[type[BaseException], ...] = (ImportError, OSError, ValueError)
    if isinstance(catalog_error, type) and issubclass(catalog_error, BaseException):
        load_errors = (*load_errors, catalog_error)
    try:
        cat = pv2.load_catalog()
    except load_errors:
        logger.warning(
            "v2_pricing_catalog_load_failed",
            exc_info=True,
            extra={"dimension": dimension, "org_id": org_id},
        )
        return None

    v2_dim = _V2_DIMENSION_ALIASES.get(dimension, dimension)
    rate_cfg = getattr(cat, "usage_rates", {}).get(v2_dim)
    if rate_cfg is None:
        retired = set(getattr(pv2, "V2_RETIRED_LEGACY_DIMENSIONS", ())) | set(
            getattr(pv2, "V2_INFORMATIONAL_DIMENSIONS", ())
        )
        if dimension in _V2_RETIRED_SIM_DIMENSIONS or v2_dim in retired:
            return Decimal(0)
        return None

    v2_plan = "developer"
    if org_id:
        try:
            from ee.cloud.billing import billing_v2_views

            from accounts.models.organization import Organization

            org = Organization.objects.filter(id=org_id).first()
            if org is not None:
                sub = billing_v2_views._subscription(org)
                state = billing_v2_views.state_for(org, sub, cat)
                if isinstance(state, dict) and state.get("plan"):
                    v2_plan = str(state["plan"])
        except ImportError:
            logger.warning("v2_plan_lookup_skipped org_id=%s", org_id, exc_info=True)

    base_usd: Decimal | None = None
    plan_usd = getattr(rate_cfg, "plan_usd", None)
    if plan_usd and v2_plan in plan_usd:
        base_usd = Decimal(str(plan_usd[v2_plan]))
    elif getattr(rate_cfg, "usd", None) is not None:
        base_usd = Decimal(str(rate_cfg.usd))
    elif getattr(rate_cfg, "tiers", None):
        for _up_to, tier_usd in rate_cfg.tiers:
            if tier_usd is not None and Decimal(str(tier_usd)) > 0:
                base_usd = Decimal(str(tier_usd))
                break
    if base_usd is None:
        return None

    return base_usd


def _job_org_id(job: HostedHarnessJob) -> str | None:
    org_id = getattr(job, "organization_id", None)
    if org_id:
        return str(org_id)
    workspace_id = getattr(job, "workspace_id", None)
    if workspace_id:
        try:
            from django.db import DatabaseError

            from accounts.models.workspace import Workspace

            org_pk = (
                Workspace.all_objects.filter(id=workspace_id)
                .values_list("organization_id", flat=True)
                .first()
            )
            if org_pk:
                return str(org_pk)
        except (DatabaseError, ImportError, ValueError, TypeError, AttributeError):
            return None
    return None


def _execution_org_id(test_execution_id: Any) -> str | None:
    if not test_execution_id:
        return None
    from django.core.exceptions import ValidationError
    from django.db import DatabaseError

    try:
        row = (
            TestExecution.no_workspace_objects.filter(id=test_execution_id)
            .values_list(
                "run_test__organization_id", "agent_definition__organization_id"
            )
            .first()
        )
        if row:
            org_pk = row[0] or row[1]
            if org_pk:
                return str(org_pk)
    except (
        DatabaseError,
        ImportError,
        ValidationError,
        ValueError,
        TypeError,
        AttributeError,
    ):
        return None
    return None


_SIMULATION_TIME_DIMENSIONS = frozenset({"sandbox_vcpu_hours", "sandbox_ram_gib_hours"})


def _has_simulation_time_free(org_id: str | None) -> bool:
    """Return True when simulation compute time is excluded from invoicing for ``org_id``."""
    if not org_id:
        return False
    try:
        return org_has_simulation_time_free(
            str(org_id), timezone.now().strftime("%Y-%m")
        )
    except Exception:  # noqa: BLE001 - fail closed to billable pricing on lookup failure
        logger.warning(
            "simulation_time_free_lookup_failed",
            extra={"org_id": str(org_id)},
            exc_info=True,
        )
        return False


def dimension_unit_usd(
    dimension: str,
    *,
    org_id: str | None = None,
    config: Any | None = None,
) -> Decimal:
    """List-rate US dollar price per unit for a billing dimension.

    Shared by admission checks, in-flight provisional holds, native simulation
    budget checks, and final invoice pricing. Prefers the org's active Pricing
    V2 plan rate when available, falling back to BillingConfig's first paid
    tier. Only simulations and training sessions ask for the sandbox dimensions here.
    """
    if is_oss():
        return Decimal(0)
    if dimension in _SIMULATION_TIME_DIMENSIONS and _has_simulation_time_free(org_id):
        return Decimal(0)
    if config is None:
        v2_rate = _v2_dimension_unit_usd(dimension, org_id=org_id)
        if v2_rate is not None:
            return v2_rate
        from ee.usage.services.config import BillingConfig

        config = BillingConfig.get()
    return _paid_unit_usd(config, dimension)


def hosted_sandbox_rates_usd(
    *,
    org_id: str | None = None,
    config: Any | None = None,
) -> tuple[Decimal, Decimal]:
    """List-rate US dollar price per vCPU hour and per GiB hour of a hosted run's
    sandbox.

    The invoice of a legacy V1 plan has no line for sandbox time, so there it costs
    nothing and never uses up a run limit or an Epoch spending cap.
    """
    if org_id and not _org_uses_v2_pricing(org_id):
        return Decimal(0), Decimal(0)
    return (
        dimension_unit_usd("sandbox_vcpu_hours", org_id=org_id, config=config),
        dimension_unit_usd("sandbox_ram_gib_hours", org_id=org_id, config=config),
    )


def voice_simulation_pricing_unit_usd(
    *, org_id: str | None = None, config: Any | None = None
) -> Decimal:
    """Return a non-zero reference unit rate when voice simulation is priced.

    Under Pricing V2, separate per-minute ``voice_sim_minutes`` pricing is
    retired ($0) and voice simulation is billed via model credits and sandbox
    compute. Checking the uniform simulation dimensions confirms that voice run
    caps and cost estimates have active pricing to enforce against.
    """
    voice_rate = dimension_unit_usd("voice_sim_minutes", org_id=org_id, config=config)
    if voice_rate > 0:
        return voice_rate
    for uniform_dim in _UNIFORM_SIM_PRICING_DIMENSIONS:
        uniform_usd = dimension_unit_usd(uniform_dim, org_id=org_id, config=config)
        if uniform_usd > 0:
            return uniform_usd
    return Decimal(0)


def rl_environment_credits_for_usd(usd: Decimal | int | float | None) -> float:
    """Credits (100 per US dollar) that RL environment model spend uses, such as
    harness authoring and agent readings, at the rate the billing catalog sets for
    RL environment model usage. Without that rate, the plain AI credit conversion."""
    from ee.usage.services.config import BillingConfig

    cost = Decimal(str(usd or 0))
    rate = _v2_dimension_unit_usd("rl_environment_model_usd")
    if cost <= 0 or rate is None or rate <= 0:
        return float(BillingConfig.get().calculate_ai_credits(cost))
    return float(cost * rate / Decimal("0.01"))


def ai_credits_for_usd(usd: Decimal | int | float | None, org_id: Any = None) -> float:
    """Convert raw LLM USD cost to the AI credits the organization's plan is billed;
    0.0 when cloud billing is inactive."""
    if not is_cloud_billing_active():
        return 0.0
    from ee.usage.services.config import BillingConfig
    from ee.usage.services.plan_credits import billed_credits

    credits = float(BillingConfig.get().calculate_ai_credits(usd or 0))
    return billed_credits(org_id, credits, properties={"raw_cost_usd": usd or 0})


def resolve_run_limit(
    workspace_id: Any,
    requested_max_credits: Decimal | int | None,
    *,
    apply_policy: bool,
    voice: bool,
    clamp_to_policy: bool = False,
    org_id: str | None = None,
) -> Decimal | int | None:
    """Resolve and validate a run's credit limit, in $1.00 credits, against cloud billing,
    workspace policy, and dimension pricing.

    - On OSS or self-hosted EE, an explicit limit is refused (`run_limit_unavailable`);
      omitted limits resolve to None so runs still start.
    - When `apply_policy` is True, an omitted limit defaults to the workspace ceiling,
      and a requested limit above the ceiling is refused (`run_limit_over_policy`) unless
      `clamp_to_policy` is True (used by Run again), in which case it clamps to the ceiling.
    - Any resolved limit requires a non-zero list rate for the run's dimension
      (`run_limit_unpriced`); a run without a limit still starts. A rate that cannot be
      read refuses the run too (`usage_check_failed`).
    """
    if not is_cloud_billing_active():
        if requested_max_credits is not None:
            raise HostedHarnessError(
                "run_limit_unavailable",
                "Run credit limits are only available with cloud billing.",
                status_code=422,
            )
        return None

    if apply_policy:
        policy_max = workspace_max_run_credits(workspace_id)
        if requested_max_credits is not None:
            if policy_max is not None and requested_max_credits > policy_max:
                if clamp_to_policy:
                    resolved: Decimal | int | None = policy_max
                else:
                    raise HostedHarnessError(
                        "run_limit_over_policy",
                        f"Run limit cannot exceed the workspace maximum of {policy_max} credits.",
                        status_code=422,
                        details={"max_allowed": policy_max},
                    )
            else:
                resolved = requested_max_credits
        else:
            resolved = policy_max
    else:
        resolved = requested_max_credits

    if resolved is not None:
        dimension = "voice_sim_minutes" if voice else "text_sim_tokens"
        resolved_org_id: str | None = str(org_id) if org_id else None
        if resolved_org_id is None and workspace_id is not None:
            try:
                from accounts.models.workspace import Workspace

                org_pk = (
                    Workspace.all_objects.filter(id=workspace_id)
                    .values_list("organization_id", flat=True)
                    .first()
                )
                if org_pk:
                    resolved_org_id = str(org_pk)
            except (ImportError, LookupError, TypeError, ValueError):
                resolved_org_id = None
        try:
            if voice:
                unit_usd = voice_simulation_pricing_unit_usd(org_id=resolved_org_id)
            else:
                unit_usd = dimension_unit_usd(dimension, org_id=resolved_org_id)
        except Exception as exc:
            logger.exception("run_limit_price_lookup_failed dimension=%s", dimension)
            raise HostedHarnessError(
                "usage_check_failed",
                "Unable to verify run credit limit right now.",
                status_code=422,
            ) from exc
        if unit_usd <= 0:
            raise HostedHarnessError(
                "run_limit_unpriced",
                f"No price is set for {'voice' if voice else 'text'} simulation; "
                "cannot enforce a credit limit.",
                status_code=422,
            )
    return resolved


def _action_sum_sql(action: str) -> RawSQL:
    return RawSQL(
        "(SELECT COALESCE(SUM("
        "  CASE "
        "    WHEN jsonb_typeof(record) = 'object' "
        "      AND record->>'action' = %s "
        "      AND (record->>'amount') ~ '^([0-9]+(\\.[0-9]+)?|\\.[0-9]+)$' "
        "      AND (record->>'failure_domain' IS NULL "
        "           OR NOT (record->>'failure_domain' = ANY(%s))) "
        "    THEN (record->>'amount')::numeric "
        "    ELSE 0 "
        "  END"
        "), 0) "
        "FROM jsonb_array_elements("
        "  CASE "
        "    WHEN jsonb_typeof(usage_report->'records') = 'array' "
        "    THEN usage_report->'records' "
        "    ELSE '[]'::jsonb "
        "  END"
        ") AS record)",
        (action, list(_EXCLUDED_FAILURE_DOMAINS)),
        output_field=DecimalField(max_digits=20, decimal_places=6),
    )


def _sum_legacy_reports(legacy_reports: Any) -> dict[str, Decimal]:
    usage = {
        "text_sim_tokens": Decimal(0),
        "voice_sim_minutes": Decimal(0),
    }
    if not isinstance(legacy_reports, dict):
        return usage
    for report in legacy_reports.values():
        if not isinstance(report, dict):
            continue
        records = report.get("records")
        if not isinstance(records, list):
            continue
        for item in records:
            if not isinstance(item, dict):
                continue
            try:
                amount = Decimal(str(item.get("amount") or 0))
            except (InvalidOperation, ValueError, TypeError):
                continue
            if amount <= 0:
                continue
            if item.get("failure_domain") in PLATFORM_FAILURE_DOMAINS:
                continue
            action = item.get("action")
            if action == "text_call":
                usage["text_sim_tokens"] += amount
            elif action == "voice_call":
                usage["voice_sim_minutes"] += amount
    return usage


def provisional_sim_usage(job: HostedHarnessJob) -> dict[str, Decimal]:
    """Derive provisional simulation usage directly from attempt usage reports in Postgres.

    Skips zero-amount records and platform-failure domains so ingestion never depends on
    pricing and no stored counter can drift from usage reports.
    """
    attempts = HostedHarnessAttempt.no_workspace_objects.filter(
        job_id=job.id, usage_report__isnull=False
    )
    totals = attempts.aggregate(
        text_sim_tokens=Coalesce(
            Sum(_action_sum_sql("text_call")),
            Value(Decimal(0)),
            output_field=DecimalField(max_digits=20, decimal_places=6),
        ),
        voice_sim_minutes=Coalesce(
            Sum(_action_sum_sql("voice_call")),
            Value(Decimal(0)),
            output_field=DecimalField(max_digits=20, decimal_places=6),
        ),
    )
    usage = {
        "text_sim_tokens": Decimal(totals["text_sim_tokens"] or 0),
        "voice_sim_minutes": Decimal(totals["voice_sim_minutes"] or 0),
    }
    # Legacy jobs before attempt.usage_report kept reports inside job.payload.metadata.
    if usage["text_sim_tokens"] == 0 and usage["voice_sim_minutes"] == 0:
        legacy_reports = ((job.payload or {}).get("metadata") or {}).get(
            _REPORT_KEY
        ) or {}
        if (
            isinstance(legacy_reports, dict)
            and legacy_reports
            and not attempts.exists()
        ):
            return _sum_legacy_reports(legacy_reports)
    return usage


def _sandbox_compute_usage_from_observations(
    job: HostedHarnessJob,
    observations: Sequence[Any],
) -> dict[str, Decimal]:
    """Sum billable sandbox compute usage from already-fetched attempt runtime dicts."""
    total_seconds = Decimal("0")
    total_vcpu_hours = Decimal("0")
    total_ram_gib_hours = Decimal("0")
    default_cap = None
    for obs in observations:
        if not isinstance(obs, dict) or not obs:
            continue
        secs_raw = obs.get("billable_seconds")
        if secs_raw is None:
            secs_raw = obs.get("billed_seconds")
        if secs_raw is None:
            secs_raw = obs.get("seconds")
        secs = max(Decimal("0"), Decimal(str(secs_raw or 0)))
        if secs <= 0:
            continue
        vcpu_raw = obs.get("billed_vcpus")
        ram_raw = obs.get("billed_ram_gib")
        if vcpu_raw is not None and ram_raw is not None:
            try:
                vcpus = Decimal(str(vcpu_raw))
                ram_gib = Decimal(str(ram_raw))
            except (ArithmeticError, TypeError, ValueError):
                vcpus = Decimal("0")
                ram_gib = Decimal("0")
        else:
            vcpus = Decimal("0")
            ram_gib = Decimal("0")
        if vcpus <= 0 or ram_gib <= 0:
            if default_cap is None:
                from simulate.services.harness_capacity import configured_capacity

                default_cap = configured_capacity(job.payload)
            if vcpus <= 0:
                vcpus = Decimal(str(default_cap.cpu_units))
            if ram_gib <= 0:
                ram_gib = Decimal(str(default_cap.memory_mb)) / Decimal("1024")
        hours = secs / Decimal("3600")
        total_seconds += secs
        total_vcpu_hours += hours * vcpus
        total_ram_gib_hours += hours * ram_gib
    return {
        "sandbox_seconds": total_seconds.quantize(Decimal("0.000001")),
        "sandbox_vcpu_hours": total_vcpu_hours.quantize(Decimal("0.000001")),
        "sandbox_ram_gib_hours": total_ram_gib_hours.quantize(Decimal("0.000001")),
    }


def provisional_sim_usage_batch(
    jobs: Sequence[HostedHarnessJob],
) -> dict[UUID, dict[str, Decimal]]:
    """Derive provisional simulation + sandbox compute usage for many jobs in one Postgres query."""
    if not jobs:
        return {}
    job_ids = [job.id for job in jobs]
    rows = (
        HostedHarnessAttempt.no_workspace_objects.filter(
            Q(usage_report__isnull=False) | Q(sandbox_runtime__isnull=False),
            job_id__in=job_ids,
        )
        .values("job_id")
        .annotate(
            text_sim_tokens=Coalesce(
                Sum(_action_sum_sql("text_call"), filter=Q(usage_report__isnull=False)),
                Value(Decimal(0)),
                output_field=DecimalField(max_digits=20, decimal_places=6),
            ),
            voice_sim_minutes=Coalesce(
                Sum(
                    _action_sum_sql("voice_call"), filter=Q(usage_report__isnull=False)
                ),
                Value(Decimal(0)),
                output_field=DecimalField(max_digits=20, decimal_places=6),
            ),
            sandbox_runtimes=JSONBAgg(
                "sandbox_runtime", filter=Q(sandbox_runtime__isnull=False)
            ),
        )
    )
    by_job: dict[UUID, dict[str, Any]] = {}
    for row in rows:
        by_job[row["job_id"]] = row
    out: dict[UUID, dict[str, Decimal]] = {}
    for job in jobs:
        job_row = by_job.get(job.id)
        if job_row is not None:
            sbx = _sandbox_compute_usage_from_observations(
                job, job_row.get("sandbox_runtimes") or ()
            )
            out[job.id] = {
                "text_sim_tokens": Decimal(job_row["text_sim_tokens"] or 0),
                "voice_sim_minutes": Decimal(job_row["voice_sim_minutes"] or 0),
                **sbx,
            }
            continue
        legacy_reports = ((job.payload or {}).get("metadata") or {}).get(
            _REPORT_KEY
        ) or {}
        out[job.id] = {
            **_sum_legacy_reports(legacy_reports),
            "sandbox_seconds": Decimal("0.000000"),
            "sandbox_vcpu_hours": Decimal("0.000000"),
            "sandbox_ram_gib_hours": Decimal("0.000000"),
        }
    return out


def provisional_sim_usd(
    job: HostedHarnessJob, *, config: Any | None = None
) -> tuple[Decimal, dict[str, Decimal]]:
    """Price derived provisional simulation + sandbox compute usage at active plan rates in USD."""
    usage = provisional_sim_usage(job)
    sbx_usd, sbx_usage = sandbox_compute_usd(job, config=config)
    usage = {**usage, **sbx_usage}
    if is_oss():
        return Decimal("0.0000"), usage
    org_id = _job_org_id(job)
    text_rate = dimension_unit_usd("text_sim_tokens", org_id=org_id, config=config)
    voice_rate = dimension_unit_usd("voice_sim_minutes", org_id=org_id, config=config)
    usd = (
        usage["text_sim_tokens"] * text_rate
        + usage["voice_sim_minutes"] * voice_rate
        + sbx_usd
    ).quantize(Decimal("0.0001"))
    return usd, usage


def provisional_sim_usd_batch(
    jobs: Sequence[HostedHarnessJob], *, config: Any | None = None
) -> dict[UUID, tuple[Decimal, dict[str, Decimal]]]:
    """Price provisional simulation + sandbox compute usage for many jobs in one DB query."""
    if not jobs:
        return {}
    usages = provisional_sim_usage_batch(jobs)
    if is_oss():
        return {job_id: (Decimal("0.0000"), usage) for job_id, usage in usages.items()}
    rate_cache: dict[str | None, tuple[Decimal, Decimal]] = {}
    time_rate_cache: dict[str | None, tuple[Decimal, Decimal]] = {}
    out: dict[UUID, tuple[Decimal, dict[str, Decimal]]] = {}
    for job in jobs:
        usage = usages[job.id]
        org_id = _job_org_id(job)
        if org_id not in rate_cache:
            rate_cache[org_id] = (
                dimension_unit_usd("text_sim_tokens", org_id=org_id, config=config),
                dimension_unit_usd("voice_sim_minutes", org_id=org_id, config=config),
            )
        text_rate, voice_rate = rate_cache[org_id]
        vcpu_hours = usage.get("sandbox_vcpu_hours", Decimal("0"))
        ram_hours = usage.get("sandbox_ram_gib_hours", Decimal("0"))
        sbx_usd = Decimal("0.0000")
        # Whether this time has a price depends on the plan, so it is asked for only
        # when there is time to price.
        if vcpu_hours or ram_hours:
            if org_id not in time_rate_cache:
                time_rate_cache[org_id] = hosted_sandbox_rates_usd(
                    org_id=org_id, config=config
                )
            vcpu_rate, ram_rate = time_rate_cache[org_id]
            sbx_usd = (vcpu_hours * vcpu_rate + ram_hours * ram_rate).quantize(
                Decimal("0.0001")
            )
        out[job.id] = (
            (
                usage["text_sim_tokens"] * text_rate
                + usage["voice_sim_minutes"] * voice_rate
                + sbx_usd
            ).quantize(Decimal("0.0001")),
            usage,
        )
    return out


def pending_eval_hold_usd(
    job: HostedHarnessJob, *, include_asking_call: bool = True
) -> Decimal:
    """Option A eval-lag projection: hold Epoch's worst-case eval cost for each call with
    a billable receipt whose evals have not finished yet, plus one for the asking call
    when ``include_asking_call`` is True."""
    if not job.run_test_id:
        return Decimal("0.0000")
    from simulate.services.harness_evals import runnable_eval_config_ids

    runnable_eval_count = len(runnable_eval_config_ids(job.run_test_id))
    if runnable_eval_count == 0:
        return Decimal("0.0000")
    pending_count = (
        HostedHarnessReceipt.no_workspace_objects.filter(
            job_id=job.id,
            execution__call_execution__isnull=False,
            body__call__isnull=False,
        )
        .exclude(status="skipped")
        .exclude(body__call={})
        .exclude(body__call=[])
        .exclude(body__call="")
        .exclude(body__call=False)
        .exclude(body__call=0)
        .filter(
            Q(body__failure__isnull=True)
            | Q(body__failure__domain__isnull=True)
            | ~Q(body__failure__domain__in=PLATFORM_FAILURE_DOMAINS)
        )
        .exclude(
            execution__call_execution__status__in=(
                CallExecution.CallStatus.FAILED,
                CallExecution.CallStatus.CANCELLED,
            )
        )
        .filter(
            Q(execution__call_execution__call_metadata__isnull=True)
            | Q(execution__call_execution__call_metadata__eval_completed__isnull=True)
            | ~Q(execution__call_execution__call_metadata__eval_completed=True)
        )
        .values("execution__call_execution_id")
        .distinct()
        .count()
    )
    pending = pending_count + (1 if include_asking_call else 0)
    if pending <= 0:
        return Decimal("0.0000")
    per_eval_usd = Decimal(
        str(getattr(settings, "AGENT_FIX_WORST_CASE_USD_PER_EVAL", "0.02"))
    )
    if not _org_uses_v2_pricing(_job_org_id(job)):
        # A legacy V1 plan keeps the flat hold its run limits were set with.
        return (
            Decimal(pending) * Decimal(runnable_eval_count) * per_eval_usd
        ).quantize(Decimal("0.0001"))
    payload = getattr(job, "payload", None)
    if isinstance(payload, dict):
        turn_candidates: list[int] = []
        raw_turns = payload.get("max_turns")
        if isinstance(raw_turns, int) and not isinstance(raw_turns, bool):
            turn_candidates.append(raw_turns)
        cfg = payload.get("config")
        if isinstance(cfg, dict):
            cfg_turns = cfg.get("max_turns")
            if isinstance(cfg_turns, int) and not isinstance(cfg_turns, bool):
                turn_candidates.append(cfg_turns)
        scenarios = payload.get("scenarios")
        if isinstance(scenarios, list):
            for sc in scenarios:
                if isinstance(sc, dict):
                    sc_turns = sc.get("max_turns")
                    if isinstance(sc_turns, int) and not isinstance(sc_turns, bool):
                        turn_candidates.append(sc_turns)
        max_turns = max(turn_candidates, default=0)
        if max_turns > 20:
            # Cap at harness_call_context.MAX_TURNS (200) so hold scales with
            # the judge's transcript budget (20-turn baseline, up to 10x).
            capped_turns = min(max_turns, 200)
            turn_scale = (capped_turns + 19) // 20
            per_eval_usd = per_eval_usd * Decimal(turn_scale)
    eval_cost = getattr(job, "fix_eval_cost_usd", None)
    completed_count = getattr(job, "completed_count", 0)
    if (
        eval_cost is not None
        and isinstance(completed_count, int)
        and not isinstance(completed_count, bool)
    ):
        eval_cost_dec = Decimal(str(eval_cost))
        graded_calls = completed_count - pending_count
        if eval_cost_dec > 0 and graded_calls > 0:
            observed_per_eval = eval_cost_dec / Decimal(
                graded_calls * runnable_eval_count
            )
            if observed_per_eval > per_eval_usd:
                per_eval_usd = observed_per_eval
    return (Decimal(pending) * Decimal(runnable_eval_count) * per_eval_usd).quantize(
        Decimal("0.0001")
    )


def check_harness_usage(attempt: HostedHarnessAttempt, action: str) -> dict:
    decision = check_harness_action(str(attempt.job.organization_id), action)
    # Read the job and scan receipts without holding FOR UPDATE on the shared
    # HostedHarnessJob row so concurrent eval cost accruals do not stall behind
    # receipt scans. Acquire FOR UPDATE only when metadata or limit_reached_at
    # actually needs to be written.
    current = (
        HostedHarnessAttempt.no_workspace_objects.using("default")
        .select_related("job")
        .get(id=attempt.id)
    )
    _assert_current_attempt(current)
    job = current.job
    max_credits = job_dollar_cap(job)
    limit_hit = False
    if decision["allowed"] and max_credits is not None and is_cloud_billing_active():
        try:
            # Savepoint isolates any DatabaseError when called inside an outer
            # transaction so the fail-closed 402 refusal can still be persisted.
            with transaction.atomic():
                sim_usd, _ = provisional_sim_usd(job)
                eval_usd = (job.fix_eval_cost_usd or Decimal(0)).quantize(
                    Decimal("0.0001")
                )
                spent_credits = credits_of(sim_usd + eval_usd)
                hold_usd = pending_eval_hold_usd(job)
                projected_credits = credits_of(sim_usd + eval_usd + hold_usd)
        except Exception:
            # Fail closed with a 402 body rather than a 5xx: ALK retries 5xx six times.
            logger.exception("harness_usage_check_pricing_failed job_id=%s", job.id)
            decision = {
                "allowed": False,
                "error_code": "usage_check_failed",
                "reason": "Unable to verify run credit limit right now.",
            }
        else:
            if projected_credits >= max_credits:
                limit_hit = True
                decision = {
                    "allowed": False,
                    "error_code": "RUN_CREDIT_LIMIT",
                    "reason": f"This run reached its limit of {max_credits} credits.",
                    "current_usage": spent_credits,
                    "limit": float(max_credits),
                }
    initial_metadata = job.payload.get("metadata") or {}
    initial_usage_limit = initial_metadata.get("usage_limit")
    initial_limit_reached_at = job.limit_reached_at
    initial_eval_cost_usd = job.fix_eval_cost_usd or Decimal(0)
    needs_write = (
        not decision["allowed"]
        or "usage_limit" in initial_metadata
        or initial_limit_reached_at is not None
    )
    if not needs_write:
        return decision
    with transaction.atomic():
        job = lock_current_attempt(attempt).job
        metadata = dict(job.payload.get("metadata") or {})
        update_fields: list[str] = []
        if not decision["allowed"]:
            metadata["usage_limit"] = decision
            job.payload = {**job.payload, "metadata": metadata}
            update_fields.append("payload")
            if limit_hit and job.limit_reached_at is None:
                job.limit_reached_at = timezone.now()
                update_fields.append("limit_reached_at")
        else:
            # Avoid clearing a newer limit written concurrently between the
            # unlocked read and FOR UPDATE.
            locked_eval_cost_usd = job.fix_eval_cost_usd or Decimal(0)
            if (
                job.limit_reached_at == initial_limit_reached_at
                and metadata.get("usage_limit") == initial_usage_limit
                and locked_eval_cost_usd <= initial_eval_cost_usd
            ):
                if "usage_limit" in metadata:
                    metadata.pop("usage_limit")
                    job.payload = {**job.payload, "metadata": metadata}
                    update_fields.append("payload")
                if job.limit_reached_at is not None:
                    job.limit_reached_at = None
                    update_fields.append("limit_reached_at")
        if update_fields:
            update_fields.append("updated_at")
            job.save(update_fields=update_fields)
    return decision


def native_sim_usage(test_execution_id: Any) -> dict[str, Decimal]:
    """Derive billed simulation usage for a native (non-hosted) TestExecution.

    Tracks both ``voice_sim_minutes`` duration telemetry (per-second with a
    10-second floor, summed before dividing) and ``rl_environment_model_usd``
    (simulator STT + LLM + TTS provider cost) for uniform V2 pricing and
    per-run credit limit enforcement.
    """
    voice_seconds = Decimal(0)
    voice_model_usd = Decimal(0)
    rows = CallExecution.no_workspace_objects.filter(
        test_execution_id=test_execution_id,
        deleted=False,
        duration_seconds__gt=0,
    ).values_list(
        "simulation_call_type",
        "duration_seconds",
        "stt_cost_cents",
        "llm_cost_cents",
        "tts_cost_cents",
        "cost_cents",
        "call_metadata",
    )
    for raw_row in rows:
        row: tuple[Any, ...] = tuple(raw_row)
        call_type = row[0]
        duration_seconds = row[1]
        if call_type == CallExecution.SimulationCallType.VOICE and duration_seconds:
            voice_seconds += billable_voice_sim_seconds(duration_seconds)
            voice_model_usd += native_voice_provider_cost_from_fields(
                duration_seconds=duration_seconds,
                stt_cost_cents=row[2] if len(row) > 2 else None,
                llm_cost_cents=row[3] if len(row) > 3 else None,
                tts_cost_cents=row[4] if len(row) > 4 else None,
                cost_cents=row[5] if len(row) > 5 else None,
                trust_cost_columns=has_verified_system_engine_costs(
                    row[6] if len(row) > 6 else None
                ),
                exact_cost_micros=verified_system_engine_cost_micros(
                    row[6] if len(row) > 6 else None
                ),
            )
    return {
        "text_sim_tokens": Decimal(0),
        "voice_sim_minutes": voice_sim_seconds_to_minutes(voice_seconds),
        "rl_environment_model_usd": voice_model_usd.quantize(Decimal("0.000001")),
    }


def native_sim_usd(
    test_execution_id: Any,
    *,
    org_id: str | None = None,
    config: Any | None = None,
) -> tuple[Decimal, dict[str, Decimal]]:
    usage = native_sim_usage(test_execution_id)
    if is_oss():
        return Decimal("0.0000"), usage
    resolved_org_id = str(org_id) if org_id else _execution_org_id(test_execution_id)
    voice_rate = dimension_unit_usd(
        "voice_sim_minutes", org_id=resolved_org_id, config=config
    )
    if voice_rate > 0:
        usd = (usage["voice_sim_minutes"] * voice_rate).quantize(Decimal("0.0001"))
        return usd, usage
    model_rate = dimension_unit_usd(
        "rl_environment_model_usd", org_id=resolved_org_id, config=config
    )
    usd = (usage["rl_environment_model_usd"] * model_rate).quantize(Decimal("0.0001"))
    return usd, usage


def native_pending_eval_hold_usd(
    execution: TestExecution, *, include_asking_call: bool = True
) -> Decimal:
    """Option A eval-lag projection for a native voice run."""
    if not execution.run_test_id:
        return Decimal("0.0000")
    from simulate.services.harness_evals import runnable_eval_config_ids

    runnable_eval_count = len(runnable_eval_config_ids(execution.run_test_id))
    if runnable_eval_count == 0:
        return Decimal("0.0000")
    pending_calls = (
        CallExecution.no_workspace_objects.filter(
            test_execution_id=execution.id,
            deleted=False,
            duration_seconds__gt=0,
        )
        .exclude(
            status__in=(
                CallExecution.CallStatus.FAILED,
                CallExecution.CallStatus.CANCELLED,
            )
        )
        .exclude(call_metadata__eval_completed=True)
        .count()
    )
    pending = pending_calls + (1 if include_asking_call else 0)
    if pending <= 0:
        return Decimal("0.0000")
    per_eval_usd = Decimal(
        str(getattr(settings, "AGENT_FIX_WORST_CASE_USD_PER_EVAL", "0.02"))
    )
    return (Decimal(pending) * Decimal(runnable_eval_count) * per_eval_usd).quantize(
        Decimal("0.0001")
    )


def _mark_native_call_usage_exhausted(call_id: Any) -> None:
    """Stamp a refused native call as unstarted due to usage exhaustion."""
    from simulate.services.scoring_status import locked_call_metadata_update

    def _mark_exhausted(call_meta: dict[str, Any]) -> None:
        call_meta["failure_code"] = "usage_exhausted"
        call_meta["failure_domain"] = "platform_sync"

    try:
        locked_call_metadata_update(call_id, _mark_exhausted)
    except Exception:
        logger.exception("native_run_mark_call_exhausted_failed call_id=%s", call_id)


def record_native_org_usage_refusal(
    test_execution_id: Any,
    *,
    call_id: Any | None = None,
    error_code: str | None = None,
    reason: str = "Usage limit exceeded",
) -> None:
    """Record an organization-level usage refusal on a native run and its call so
    `stopped_by`, `not_started`, and Resume treat org-limit stops consistently."""
    if test_execution_id:
        with transaction.atomic():
            execution = (
                TestExecution.no_workspace_objects.select_for_update()
                .filter(id=test_execution_id)
                .first()
            )
            if execution is not None:
                metadata = dict(execution.execution_metadata or {})
                existing_budget = metadata.get(NATIVE_RUN_BUDGET_KEY)
                if isinstance(existing_budget, dict) or is_cloud_billing_active():
                    budget = (
                        dict(existing_budget)
                        if isinstance(existing_budget, dict)
                        else {
                            "max_credits": None,
                            "eval_cost_usd": "0.0000",
                            "unit": RUN_BUDGET_UNIT_USD,
                        }
                    )
                    budget["usage_limit"] = {
                        "allowed": False,
                        "error_code": error_code or "ORG_USAGE_LIMIT",
                        "reason": reason or "Usage limit exceeded",
                    }
                    metadata[NATIVE_RUN_BUDGET_KEY] = budget
                    execution.execution_metadata = metadata
                    execution.save(update_fields=["execution_metadata", "updated_at"])
    if call_id:
        _mark_native_call_usage_exhausted(call_id)


def check_native_run_usage(
    test_execution_id: Any, *, call_id: Any | None = None
) -> dict[str, Any]:
    """Per-call credit limit admission check for native voice runs."""
    if not test_execution_id or not is_cloud_billing_active():
        return {"allowed": True}
    # Read the execution and scan call receipts without holding FOR UPDATE on
    # TestExecution so concurrent eval cost accruals never stall behind receipt
    # scans. Acquire FOR UPDATE only when run_budget metadata needs to change.
    execution = TestExecution.no_workspace_objects.filter(id=test_execution_id).first()
    if execution is None:
        return {"allowed": True}
    metadata = dict(execution.execution_metadata or {})
    budget = dict(metadata.get(NATIVE_RUN_BUDGET_KEY) or {})
    max_credits = budget.get("max_credits")
    if max_credits is None:
        return {"allowed": True}
    initial_usage_limit = budget.get("usage_limit")
    initial_limit_reached_at = budget.get("limit_reached_at")
    initial_eval_cost_usd = Decimal(str(budget.get("eval_cost_usd") or "0"))
    limit_hit = False
    decision: dict[str, Any] = {"allowed": True}
    try:
        with transaction.atomic():
            sim_usd, _ = native_sim_usd(execution.id)
            eval_usd = initial_eval_cost_usd.quantize(Decimal("0.0001"))
            spent_credits = credits_of(sim_usd + eval_usd)
            hold_usd = native_pending_eval_hold_usd(execution)
            projected_credits = credits_of(sim_usd + eval_usd + hold_usd)
    except Exception:
        logger.exception(
            "native_run_usage_check_pricing_failed test_execution_id=%s",
            execution.id,
        )
        decision = {
            "allowed": False,
            "error_code": "usage_check_failed",
            "reason": "Unable to verify run credit limit right now.",
        }
    else:
        if projected_credits >= max_credits:
            limit_hit = True
            decision = {
                "allowed": False,
                "error_code": "RUN_CREDIT_LIMIT",
                "reason": f"This run reached its limit of {max_credits} credits.",
                "current_usage": spent_credits,
                "limit": float(max_credits),
            }
    needs_write = (
        not decision["allowed"]
        or "usage_limit" in budget
        or bool(initial_limit_reached_at)
    )
    if needs_write:
        with transaction.atomic():
            locked = (
                TestExecution.no_workspace_objects.select_for_update()
                .filter(id=test_execution_id)
                .first()
            )
            if locked is not None:
                locked_metadata = dict(locked.execution_metadata or {})
                locked_budget = dict(locked_metadata.get(NATIVE_RUN_BUDGET_KEY) or {})
                changed = False
                if not decision["allowed"]:
                    locked_budget["usage_limit"] = decision
                    if limit_hit and not locked_budget.get("limit_reached_at"):
                        locked_budget["limit_reached_at"] = timezone.now().isoformat()
                    changed = True
                else:
                    # Avoid clearing a newer limit written concurrently between
                    # the unlocked read and FOR UPDATE.
                    locked_eval_cost_usd = Decimal(
                        str(locked_budget.get("eval_cost_usd") or "0")
                    )
                    if (
                        locked_budget.get("limit_reached_at")
                        == initial_limit_reached_at
                        and locked_budget.get("usage_limit") == initial_usage_limit
                        and locked_eval_cost_usd <= initial_eval_cost_usd
                    ):
                        if "usage_limit" in locked_budget:
                            locked_budget.pop("usage_limit", None)
                            changed = True
                        if locked_budget.get("limit_reached_at"):
                            locked_budget["limit_reached_at"] = None
                            changed = True
                if changed:
                    locked_metadata[NATIVE_RUN_BUDGET_KEY] = locked_budget
                    locked.execution_metadata = locked_metadata
                    locked.save(update_fields=["execution_metadata", "updated_at"])

    if not decision["allowed"] and call_id:
        _mark_native_call_usage_exhausted(call_id)
    return decision


ORG_USAGE_ADMISSION_LOCK_PREFIX = "simulate.usage.org_admission:"


def lock_org_usage_admission(organization_id: str) -> None:
    """Acquire the shared per-org transaction advisory lock for simulation run starts."""
    from simulate.services.harness_agent_versions import advisory_xact_lock

    advisory_xact_lock(f"{ORG_USAGE_ADMISSION_LOCK_PREFIX}{organization_id}")


def _per_call_amount(action: str) -> float:
    """Return the configured per-call billing amount for *action* (default 1.0)."""
    if is_oss():
        return 1.0
    try:
        from ee.usage.services.config import BillingConfig

        cfg = BillingConfig.get().get_call_type(action)
        if cfg.per_call is not None and float(cfg.per_call) > 0:
            return float(cfg.per_call)
    except Exception:  # noqa: BLE001 - the usage check after this reports a broken config
        return 1.0
    return 1.0


def _active_in_flight_runs_for_action(
    organization_id: str,
    action: str,
    *,
    exclude_job_id: Any = None,
) -> int:
    """Count non-terminal hosted harness call runs already admitted for *organization_id*
    on the given call rail (``voice_call`` or ``text_call``) in one index-friendly query."""
    from simulate.services.hosted_harness import _resolve_scenario_modality

    qs = (
        HostedHarnessJob.no_workspace_objects.filter(
            organization_id=organization_id,
            state__in=_ACTIVE_JOB_STATES,
            environment_id__isnull=False,
        )
        .select_related("environment")
        .only("id", "stage_outputs", "environment_id", "environment__stage_outputs")
    )
    if exclude_job_id is not None:
        qs = qs.exclude(id=exclude_job_id)
    count = 0
    for active in qs:
        target = active.environment if active.environment is not None else active
        active_action = (
            "voice_call"
            if _resolve_scenario_modality(target, {}) == "voice"
            else "text_call"
        )
        if active_action == action:
            count += 1
    return count


def check_harness_action(
    organization_id: str, action: str, *, amount: float = 0
) -> dict:
    if action not in _ACTIONS:
        raise HostedHarnessError(
            "usage_action_invalid", "Unsupported hosted harness usage action."
        )
    if is_oss():
        return {"allowed": True}
    from ee.usage.services.metering import check_usage

    if amount:
        return check_usage(organization_id, action, amount=amount).model_dump(
            mode="json"
        )
    return check_usage(organization_id, action).model_dump(mode="json")


def _require_harness_action(
    organization_id: str, action: str, *, amount: float = 0
) -> None:
    decision = (
        check_harness_action(organization_id, action, amount=amount)
        if amount
        else check_harness_action(organization_id, action)
    )
    if decision["allowed"]:
        return
    from ee.usage.exceptions import UsageLimitExceeded
    from ee.usage.schemas.events import CheckResult

    raise UsageLimitExceeded(CheckResult.model_validate(decision))


def usage_limit_error(exc: Exception) -> HostedHarnessError | None:
    """A usage refusal as a hosted harness error, for a caller that reads only that shape:
    the fix engine tells the organization's plan limit apart from the fix's own budget.
    """
    if is_oss():
        return None
    from ee.usage.exceptions import UsageLimitExceeded

    if not isinstance(exc, UsageLimitExceeded):
        return None
    return HostedHarnessError(
        "usage_limit",
        exc.check_result.reason or "the organization's usage limit is reached",
        status_code=402,
    )


def require_harness_authoring(organization_id: str) -> None:
    _require_harness_action(organization_id, "harness_authoring")


def require_agent_fix_usage(organization_id: str) -> None:
    _require_harness_action(organization_id, "agent_fix")


def require_harness_call_usage(job: HostedHarnessJob) -> None:
    from simulate.services.hosted_harness import _resolve_scenario_modality

    action = (
        "voice_call" if _resolve_scenario_modality(job, {}) == "voice" else "text_call"
    )
    _require_harness_action(str(job.organization_id), action)


def native_call_action(modality: str | None) -> str:
    """The metered call type for a native call: ``voice_call`` for voice, else
    ``text_call``, the type the call's usage is recorded as."""
    return (
        "voice_call"
        if modality == AgentDefinition.AgentTypeChoices.VOICE
        else "text_call"
    )


def native_call_action_for_call(call_id: Any) -> str:
    """``native_call_action`` for a stored call; ``voice_call`` when it is not found."""
    call_type = (
        CallExecution.no_workspace_objects.filter(id=call_id)
        .values_list("simulation_call_type", flat=True)
        .first()
    )
    return native_call_action(call_type or CallExecution.SimulationCallType.VOICE)


def require_native_call_usage(
    run_test: RunTest,
    test_execution: TestExecution | None = None,
    *,
    job: HostedHarnessJob | None = None,
    action: str | None = None,
) -> None:
    """Refuse a native run or rerun up front when the org's call allowance is used up."""
    if action is None and job is not None:
        # A repository-backed run: its saved contract owns the modality.
        return require_harness_call_usage(job)
    if action is None:
        agent_type = None
        if run_test.agent_definition is not None:
            from simulate.services.hosted_runner import agent_field_for_run

            agent_type = agent_field_for_run(
                run_test,
                "agent_type",
                run_test.agent_definition.agent_type,
                test_execution=test_execution,
            )
        action = native_call_action(agent_type)
    _require_harness_action(str(run_test.organization_id), action)


def refuse_call_run_over_usage(job: HostedHarnessJob) -> None:
    """``require_harness_call_usage``, refusing as a 402 ``usage_limit`` harness error
    for a rerun or resume path that answers harness errors as they are stated."""
    try:
        require_harness_call_usage(job)
    except Exception as exc:
        refusal = usage_limit_error(exc)
        if refusal is None:
            raise
        raise refusal from exc


def admit_harness_call_run(
    job: HostedHarnessJob,
    *,
    as_harness_error: bool = False,
    exclude_job_id: Any = None,
    lock_already_held: bool = False,
) -> None:
    """Serialize simulation call-run admission per organization and reserve
    against in-flight runs so concurrent starts cannot overshoot the usage limit."""
    from simulate.services.hosted_harness import _resolve_scenario_modality

    org_id = str(job.organization_id)
    if not lock_already_held:
        lock_org_usage_admission(org_id)
    action = (
        "voice_call" if _resolve_scenario_modality(job, {}) == "voice" else "text_call"
    )
    in_flight = _active_in_flight_runs_for_action(
        org_id, action, exclude_job_id=exclude_job_id
    )
    try:
        if in_flight == 0:
            require_harness_call_usage(job)
        else:
            reserved_amount = (in_flight + 1) * _per_call_amount(action)
            _require_harness_action(org_id, action, amount=reserved_amount)
    except Exception as exc:
        if as_harness_error:
            refusal = usage_limit_error(exc)
            if refusal is not None:
                raise refusal from exc
        raise


def require_harness_run_usage(organization_id: str, payload: dict) -> None:
    """Check authoring and any call rail that the submitted connector identifies."""

    require_harness_authoring(organization_id)
    agent = payload.get("agent") or {}
    config = agent.get("config") or {}
    metadata = payload.get("metadata") or {}
    modality = str(metadata.get("modality") or config.get("modality") or "").lower()
    connector = str(agent.get("connector") or "").lower()
    if modality == "text" or connector == "retell_chat":
        actions = ("text_call",)
    elif modality == "voice" or connector in _VOICE_CONNECTORS:
        actions = ("voice_call",)
    else:
        # ``auto`` can resolve to either lane only after the authored contract is available.
        # The guest still performs the dimension-specific check immediately before dialing.
        actions = ()
    for action in actions:
        _require_harness_action(organization_id, action)


def require_harness_source_call_usage(
    organization_id: str, payload: dict, detected_connectors
) -> None:
    """Check the voice rail for an ``auto`` source whose scan found a voice provider."""

    agent = payload.get("agent") or {}
    config = agent.get("config") or {}
    metadata = payload.get("metadata") or {}
    modality = str(metadata.get("modality") or config.get("modality") or "").lower()
    connector = str(agent.get("connector") or "").lower()
    if connector != "auto" or modality in {"text", "voice"}:
        return
    if _VOICE_CONNECTORS & set(detected_connectors):
        _require_harness_action(organization_id, "voice_call")


def record_harness_usage(
    attempt: HostedHarnessAttempt,
    report: dict,
    *,
    emit: bool = True,
    guest: bool = False,
) -> dict:
    normalized = json.loads(json.dumps(report, cls=DjangoJSONEncoder))
    records = normalized["records"]
    by_id = {item["id"]: item for item in records}
    if len(by_id) != len(records):
        raise HostedHarnessError(
            "usage_duplicate_id", "A report must name each action only once."
        )

    with transaction.atomic():
        current = (
            lock_current_attempt(attempt)
            if guest
            else HostedHarnessAttempt.no_workspace_objects.select_for_update().get(
                id=attempt.id
            )
        )
        old = current.usage_report
        if old is None:
            legacy_job = HostedHarnessJob.no_workspace_objects.only("payload").get(
                id=current.job_id
            )
            old = (
                (legacy_job.payload.get("metadata") or {}).get(_REPORT_KEY) or {}
            ).get(str(current.id))
        previous = {item["id"]: item for item in (old or {}).get("records", [])}
        if old is not None:
            if any(
                key in by_id and by_id[key] != item for key, item in previous.items()
            ):
                raise HostedHarnessError(
                    "usage_record_conflict",
                    "A finalized usage record cannot change.",
                    status_code=409,
                )
            if not previous.keys() <= by_id.keys():
                if not by_id.keys() <= previous.keys():
                    raise HostedHarnessError(
                        "usage_report_conflict",
                        "A report must extend the previous ALK snapshot.",
                        status_code=409,
                    )
                normalized = old
        new_record_ids = frozenset(by_id) - frozenset(previous)
        if current.usage_report != normalized:
            current.usage_report = normalized
            current.save(update_fields=["usage_report", "updated_at"])
        if emit:
            transaction.on_commit(
                lambda: emit_harness_usage(
                    current,
                    normalized,
                    record_ids=new_record_ids,
                )
            )
    attempt.usage_report = normalized
    return {"accepted": True}


def is_billable_receipt(status: str, call: object, failure_domain: str | None) -> bool:
    """Whether a result receipt's call is charged: it was not skipped, it ran, and the
    platform's own infrastructure, connectivity or sync failure did not end it."""
    return (
        status != "skipped"
        and bool(call)
        and failure_domain not in PLATFORM_FAILURE_DOMAINS
    )


def _expected_harness_call_action(job: HostedHarnessJob) -> str:
    """Server-decided billing action for a hosted harness call.

    The modality the job was submitted with (its stored request, the one its
    usage admission checked) comes first, as at scenario provisioning; then
    the modality its code was authored as; text otherwise.
    """
    from simulate.services.hosted_harness import _resolve_scenario_modality

    payload = job.payload if isinstance(job.payload, dict) else {}
    metadata = payload.get("metadata") or {}
    config = (payload.get("agent") or {}).get("config") or {}
    declared = ""
    if isinstance(metadata, dict) and isinstance(config, dict):
        declared = str(metadata.get("modality") or config.get("modality") or "")
    return (
        "voice_call"
        if _resolve_scenario_modality(job, {"modality": declared.lower()}) == "voice"
        else "text_call"
    )


def _server_measured_call_usage(
    receipt: HostedHarnessReceipt | None, expected_action: str
) -> tuple[float | int, str] | None:
    """Measure a hosted call from server-side records when guest action disagrees.

    Voice calls are billed in minutes from ``CallExecution.duration_seconds``;
    text calls are billed in tokens from stored ``ChatMessageModel`` rows.
    """
    if receipt is None:
        return None
    call_execution = None
    execution = receipt.execution if receipt.execution_id else None
    if execution is not None:
        call_execution = execution.call_execution
    if call_execution is None:
        scenario = getattr(receipt, "scenario", None)
        if scenario is not None:
            call_execution = scenario.call_execution
    if call_execution is None:
        return None

    if expected_action == "voice_call":
        seconds = billable_voice_sim_seconds(call_execution.duration_seconds)
        if seconds <= 0:
            return None
        return float(voice_sim_seconds_to_minutes(seconds)), "minutes"

    if expected_action == "text_call":
        from simulate.services.test_executor import text_call_usage_totals

        _, total_tokens = text_call_usage_totals(call_execution)
        if total_tokens <= 0:
            return None
        return int(total_tokens), "tokens"

    return None


def _billable_records_with_receipts(
    attempt: HostedHarnessAttempt,
    report: dict,
    *,
    record_ids: frozenset[str] | None = None,
    prefetched_receipts=None,
):
    cached = (
        prefetched_receipts
        if prefetched_receipts is not None
        else getattr(attempt, "_prefetched_objects_cache", {}).get("result_receipts")
    )
    if cached is not None:
        receipt_iter = cached
    elif record_ids is not None:
        needed_keys = {
            str(item["scenario_key"])
            for item in report["records"]
            if item["id"] in record_ids and item.get("scenario_key")
        }
        if not needed_keys:
            return
        receipt_iter = attempt.result_receipts.filter(
            Q(execution__execution_key__in=needed_keys)
            | Q(scenario__scenario_key__in=needed_keys)
        ).select_related(
            "scenario",
            "scenario__call_execution",
            "execution",
            "execution__call_execution",
        )
    else:
        receipt_iter = attempt.result_receipts.select_related(
            "scenario",
            "scenario__call_execution",
            "execution",
            "execution__call_execution",
        ).all()
    receipts = {
        (
            receipt.execution.execution_key
            if receipt.execution_id
            else receipt.scenario.scenario_key
        ): receipt
        for receipt in receipt_iter
    }
    history = attempt.receipt_history or {}
    expected_call_action = _expected_harness_call_action(attempt.job)
    for item in report["records"]:
        if record_ids is not None and item["id"] not in record_ids:
            continue
        is_mismatched_call = (
            item.get("action") in ("text_call", "voice_call")
            and item.get("action") != expected_call_action
        )
        if not item["amount"] and not is_mismatched_call:
            continue
        receipt = receipts.get(item["scenario_key"])
        if receipt is not None:
            receipt_status = receipt.status
            receipt_body = receipt.body
        else:
            historical = history.get(item["scenario_key"])
            if historical is None:
                continue
            receipt_status = historical["status"]
            receipt_body = historical["body"]
        if not is_billable_receipt(
            receipt_status,
            receipt_body.get("call"),
            (receipt_body.get("failure") or {}).get("domain"),
        ):
            continue
        if item.get("failure_domain") in PLATFORM_FAILURE_DOMAINS:
            continue
        # Hosted simulator usage is always platform-funded.  Keep the guest field in properties
        # for audit, but never let an untrusted value suppress a billable simulator call.
        yield item, receipt


def _billable_records(
    attempt: HostedHarnessAttempt,
    report: dict,
    *,
    record_ids: frozenset[str] | None = None,
    prefetched_receipts=None,
):
    for item, _receipt in _billable_records_with_receipts(
        attempt,
        report,
        record_ids=record_ids,
        prefetched_receipts=prefetched_receipts,
    ):
        yield item


def _bounded_usage_timestamp(attempt: HostedHarnessAttempt, occurred_at: str):
    timestamp = parse_datetime(occurred_at)
    if timestamp is None:
        timestamp = attempt.created_at
    if timezone.is_naive(timestamp):
        timestamp = timezone.make_aware(timestamp)
    lower = attempt.created_at
    upper = attempt.cleanup_verified_at or attempt.expires_at or timezone.now()
    if timezone.is_naive(lower):
        lower = timezone.make_aware(lower)
    if timezone.is_naive(upper):
        upper = timezone.make_aware(upper)
    return min(max(timestamp, lower), max(lower, upper))


def usage_event_id(attempt_id: UUID | str, item_id: str) -> UUID:
    """Return the deterministic billing ``event_id`` for one usage record on an attempt."""
    return uuid5(UUID(str(attempt_id)), str(item_id))


billable_records = _billable_records


_EMITTED_RECORD_IDS_TTL_SECONDS = 6 * 60 * 60


def _emitted_record_ids_cache_key(attempt_id: Any) -> str:
    return f"harness_usage:emitted:{attempt_id}"


def _get_emitted_record_ids(attempt_id: Any) -> frozenset[str]:
    try:
        cached = cache.get(_emitted_record_ids_cache_key(attempt_id))
    except Exception:  # noqa: BLE001 - cache miss falls back to idempotent full replay
        return frozenset()
    if isinstance(cached, (set, frozenset, list, tuple)):
        return frozenset(str(rid) for rid in cached if rid)
    return frozenset()


def _mark_emitted_record_ids(attempt_id: Any, record_ids: Sequence[str]) -> None:
    if not record_ids:
        return
    key = _emitted_record_ids_cache_key(attempt_id)
    try:
        existing = set(_get_emitted_record_ids(attempt_id))
        existing.update(str(rid) for rid in record_ids if rid)
        cache.set(key, existing, timeout=_EMITTED_RECORD_IDS_TTL_SECONDS)
    except Exception:  # noqa: BLE001 - cache failure never blocks billing
        return


def emit_harness_usage(
    attempt: HostedHarnessAttempt,
    report: dict,
    *,
    record_ids: frozenset[str] | None = None,
) -> None:
    if is_oss():
        return
    from ee.usage.schemas.events import UsageEvent
    from ee.usage.services.emitter import emit

    job = attempt.job
    expected_call_action = _expected_harness_call_action(job)
    # A plan from before Pricing V2 counts the calls of an older organization by themselves.
    org_id = str(job.organization_id)
    is_model_cost_counted = _org_uses_v2_pricing(org_id) or _is_new_organization(org_id)
    scenarios_with_a_call = {
        str(record.get("scenario_key"))
        for record in report["records"]
        if record.get("action") in ("text_call", "voice_call")
    }
    emitted_ids: list[str] = []
    try:
        for item, receipt in _billable_records_with_receipts(
            attempt, report, record_ids=record_ids
        ):
            event_id = usage_event_id(attempt.id, str(item["id"]))
            common_props = {
                "source": "rl_environment",
                "source_id": str(job.id),
                "harness_job_id": str(job.id),
                "attempt_id": str(attempt.id),
                "scenario_key": item["scenario_key"],
                "workspace_id": str(job.workspace_id or ""),
                "test_execution_id": str(job.test_execution_id or ""),
                "funding": item["funding"],
                "outcome": item.get("outcome", "completed"),
                "failure_domain": item.get("failure_domain"),
            }
            action = str(item.get("action") or "")
            if action in ("rl_environment_model_usd", "rl_environment_model_micros"):
                if str(item.get("funding") or "").lower() == "byok":
                    continue
                if not is_model_cost_counted:
                    # A plan from before Pricing V2 knows no model cost. It counts the
                    # call, which can still come in a later report, so nothing is
                    # counted for the cost. A run without the call shows up in the log.
                    if str(item["scenario_key"]) not in scenarios_with_a_call:
                        logger.warning(
                            "harness_usage_model_cost_without_a_call",
                            extra={
                                "harness_job_id": str(job.id),
                                "attempt_id": str(attempt.id),
                                "record_id": str(item["id"]),
                                "scenario_key": str(item["scenario_key"]),
                            },
                        )
                    continue
                raw_amount = Decimal(str(item["amount"]))
                provider_cost_usd = (
                    raw_amount / Decimal("1000000")
                    if action == "rl_environment_model_micros"
                    else raw_amount
                )
                emit_rl_environment_model_usage(
                    org_id=job.organization_id,
                    provider_cost_usd=provider_cost_usd,
                    event_id=str(event_id),
                    workspace_id=job.workspace_id,
                    harness_job_id=job.id,
                    attempt_id=attempt.id,
                    properties=common_props,
                )
                emitted_ids.append(str(item["id"]))
                continue

            raw_provider_cost = item.get("provider_cost_usd")
            has_provider_cost = (
                raw_provider_cost is not None
                and str(item.get("funding") or "").lower() != "byok"
                and Decimal(str(raw_provider_cost)) > 0
            )
            if has_provider_cost and is_model_cost_counted:
                # Platform-funded RL model call with measured provider cost: emit
                # rl_environment_model_micros only so the call is never double-billed
                # as both text_call tokens and RL environment model usage. A plan
                # from before Pricing V2 has no price for that dimension: its calls
                # stay on the tokens or minutes its invoice counts.
                emit_rl_environment_model_usage(
                    org_id=job.organization_id,
                    provider_cost_usd=raw_provider_cost,
                    event_id=str(usage_event_id(attempt.id, f"rl-model:{item['id']}")),
                    workspace_id=job.workspace_id,
                    harness_job_id=job.id,
                    attempt_id=attempt.id,
                    properties=common_props,
                )
                emitted_ids.append(str(item["id"]))
                continue

            event_type = item["action"]
            amount = item["amount"]
            extra_props: dict[str, Any] = {}
            if (
                event_type in ("text_call", "voice_call")
                and event_type != expected_call_action
            ):
                logger.warning(
                    "harness_usage_action_mismatch",
                    extra={
                        "harness_job_id": str(job.id),
                        "attempt_id": str(attempt.id),
                        "record_id": str(item["id"]),
                        "scenario_key": str(item["scenario_key"]),
                    },
                )
                measured = _server_measured_call_usage(receipt, expected_call_action)
                if measured is not None:
                    amount, unit = measured
                    event_type = expected_call_action
                    extra_props = {
                        "unit": unit,
                        "measured_by": "server_fallback",
                        "reported_action": item["action"],
                    }
                elif not amount:
                    continue
                # With no server record of the call, the reported call is billed
                # as reported: a guest's action label never suppresses a charge.
            emit(
                UsageEvent(
                    event_id=str(event_id),
                    org_id=str(job.organization_id),
                    event_type=event_type,
                    amount=amount,
                    timestamp=_bounded_usage_timestamp(attempt, item["occurred_at"]),
                    properties={**common_props, **extra_props},
                )
            )
            emitted_ids.append(str(item["id"]))
    finally:
        if emitted_ids:
            _mark_emitted_record_ids(attempt.id, emitted_ids)


def _authoring_stage_record(item: dict, at: datetime | None = None) -> dict | None:
    """Price one authoring stage at ``at``, the start of the attempt or turn it
    belongs to (the clock when None), or earlier when PLATFORM_AI_PRICES_AT
    says so."""
    from agentic_eval.core_evals.fi_utils.token_count_helper import (
        calculate_total_cost,
    )
    from agentic_eval.core_evals.run_prompt.model_pricing import (
        platform_model_pricing,
    )

    counts = {}
    for field in ("tokens_in", "tokens_out", "tokens_cached"):
        value = item.get(field, 0)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise HostedHarnessError(
                "authoring_usage_invalid",
                f"Authoring {field} must be a non-negative integer.",
            )
        counts[field] = value
    if counts["tokens_cached"] > counts["tokens_in"]:
        raise HostedHarnessError(
            "authoring_usage_invalid",
            "Cached authoring tokens cannot exceed input tokens.",
        )
    if not counts["tokens_in"] and not counts["tokens_out"]:
        return None

    stage = item.get("stage")
    raw_models = item.get("models")
    if (
        not isinstance(stage, str)
        or not isinstance(raw_models, list)
        or not all(isinstance(model, str) for model in raw_models)
    ):
        raise HostedHarnessError(
            "authoring_usage_invalid", "Invalid authoring stage or models."
        )
    stage = stage.strip()
    models = sorted(
        {
            str(model).strip()
            for model in (item.get("models") or [])
            if str(model).strip()
        }
    )
    if not stage or len(stage) > 128 or len(models) != 1:
        raise HostedHarnessError(
            "authoring_usage_invalid",
            "Each authoring stage must name exactly one priced model.",
        )

    model = models[0]
    pricing = platform_model_pricing(model, at=at)
    if (
        not isinstance(pricing, dict)
        or not {
            "input_per_1M_tokens",
            "output_per_1M_tokens",
        }
        <= pricing.keys()
    ):
        raise HostedHarnessError(
            "authoring_model_unpriced",
            f"Authoring model {model!r} has no token pricing in the platform catalog.",
        )
    cost = calculate_total_cost(
        model,
        {
            "prompt_tokens": counts["tokens_in"],
            "completion_tokens": counts["tokens_out"],
            "cached_input_tokens": counts["tokens_cached"],
        },
        at=at,
        platform=True,
    )
    if cost["pricing_source"] != "available_models":
        raise HostedHarnessError(
            "authoring_model_unpriced",
            f"Authoring model {model!r} is absent from the platform pricing catalog.",
        )
    credits = rl_environment_credits_for_usd(cost["total_cost"])
    if not all(
        math.isfinite(value) and value >= 0 for value in (cost["total_cost"], credits)
    ):
        raise HostedHarnessError(
            "authoring_usage_invalid",
            "Authoring prices must be finite and non-negative.",
        )
    return {
        "stage": stage,
        "model": model,
        **counts,
        "cost_usd": cost["total_cost"],
        "credits": credits,
        "pricing_source": cost["pricing_source"],
    }


def priced_authoring_records(
    spend: dict, at: datetime | None = None
) -> tuple[list[dict], list[dict]]:
    """Price independent stages; one unreadable stage cannot erase its siblings.

    Repeated names represent snapshots of the same stage, not additional work.
    Keep the most expensive snapshot so replay emits exactly one event per name.
    Errors contain only indices and codes, never guest values or model responses.
    Stages are priced at ``at`` (see ``_authoring_stage_record``).
    """
    records: dict[str, dict] = {}
    errors = []
    stages = spend.get("stages") or []
    if not isinstance(stages, list):
        return [], [{"code": "authoring_usage_invalid"}]
    for index, item in enumerate(stages):
        try:
            if not isinstance(item, dict):
                raise HostedHarnessError(
                    "authoring_usage_invalid", "Invalid authoring stage."
                )
            record = _authoring_stage_record(item, at=at)
        except (
            HostedHarnessError,
            TypeError,
            ValueError,
            OverflowError,
            RecursionError,
        ) as exc:
            errors.append(
                {
                    "index": index,
                    "code": getattr(exc, "code", "authoring_usage_invalid"),
                }
            )
            continue
        if record is None:
            continue
        old = records.get(record["stage"])
        if old is not None:
            errors.append({"index": index, "code": "authoring_stage_repeated"})
        if old is None or (record["credits"], record["cost_usd"]) > (
            old["credits"],
            old["cost_usd"],
        ):
            records[record["stage"]] = record
    return list(records.values()), errors


def authoring_ledger_rank(spend: dict) -> tuple[int, float]:
    """Order ledger snapshots by the stage tokens they report, then by guest total.

    Pricing-free on purpose: the poll calls this on every read, and it must not read the
    billing configuration (or need ``ee``). Within one process a ledger's token counts only
    grow, so fewer tokens means a restarted process; a guest total cannot outrank tokens.
    Only well-formed counts are summed, so one malformed stage cannot inflate the rank.
    """
    tokens = 0
    stages = spend.get("stages") if isinstance(spend, dict) else None
    for item in stages if isinstance(stages, list) else ():
        if not isinstance(item, dict):
            continue
        for field in ("tokens_in", "tokens_out"):
            value = item.get(field, 0)
            if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                tokens += value
    try:
        total = float(spend.get("total_usd") or 0) if isinstance(spend, dict) else 0.0
    except (TypeError, ValueError, OverflowError):
        total = 0.0
    return tokens, total if math.isfinite(total) and total >= 0 else 0.0


def record_harness_authoring_usage(attempt: HostedHarnessAttempt, spend: dict) -> None:
    """Price sealed authoring stages on the platform and persist replay evidence."""
    if is_oss():
        return
    records, errors = priced_authoring_records(spend, at=attempt.created_at)
    if errors:
        logger.warning(
            "Authoring stages could not be priced attempt=%s errors=%s",
            attempt.id,
            errors,
        )
    if not records:
        if float(spend.get("total_usd") or 0.0) > 0:
            # Spent but not priceable (no stage reported tokens): billing nothing must not be quiet.
            logger.error(
                "authoring spend has no billable stage attempt=%s total_usd=%s",
                attempt.id,
                spend.get("total_usd"),
            )
        return
    report = {
        "schema_version": "futureagi.harness-authoring-usage.v1",
        "records": records,
    }
    if errors:
        report["unpriced_stages"] = errors
    with transaction.atomic():
        current = HostedHarnessAttempt.no_workspace_objects.select_for_update().get(
            id=attempt.id
        )
        old = current.authoring_usage_report
        if old is None:
            legacy_job = HostedHarnessJob.all_objects.only("payload").get(
                id=current.job_id
            )
            old = (
                (legacy_job.payload.get("metadata") or {}).get(_AUTHORING_REPORT_KEY)
                or {}
            ).get(str(current.id))
        if old is not None and old != report:
            raise HostedHarnessError(
                "authoring_usage_conflict",
                "Finalized authoring usage cannot change.",
                status_code=409,
            )
        current.authoring_usage_report = report
        current.save(update_fields=["authoring_usage_report", "updated_at"])
        transaction.on_commit(lambda: emit_harness_authoring_usage(current, report))


def authoring_is_uncharged(attempt: HostedHarnessAttempt) -> bool:
    """Whether the attempt ended through our own fault (a lost sandbox, a time limit, a
    storage error), on the platform's own evidence: its authoring is then free."""
    return (
        getattr(attempt, "failure_attribution", None) == "platform_internal"
        and (attempt.terminal_failure or {}).get("evidence_source") == "platform"
    )


def emit_harness_authoring_usage(attempt: HostedHarnessAttempt, report: dict) -> None:
    try:
        from simulate.services.harness_failure_attribution import attribution_enabled
    except ModuleNotFoundError:

        def attribution_enabled() -> bool:
            return False

    if authoring_is_uncharged(attempt):
        logger.info(
            "uncharged authoring attempt=%s incident=%s",
            attempt.id,
            getattr(attempt, "incident_ref", None),
        )
        return
    if (
        attribution_enabled()
        and (
            attempt.state == HostedHarnessAttempt.State.FAILED
            or attempt.terminal_stage == "failed"
        )
        and getattr(attempt, "failure_attribution", None) is None
        and attempt.cleanup_verified_at is None
    ):
        return
    _emit_authoring_records(
        attempt.job,
        report,
        key=UUID(str(attempt.id)),
        timestamp=attempt.created_at,
        identity={"attempt_id": str(attempt.id)},
    )


def _emit_authoring_records(
    job: HostedHarnessJob,
    report: dict,
    *,
    key: UUID,
    timestamp,
    identity: dict[str, str],
) -> None:
    """One authoring usage event per priced record. Each event id derives from ``key`` and
    the record's stage, so sending a report again is dropped by the consumer as counted."""
    if is_oss():
        return
    from ee.usage.schemas.event_types import BillingEventType
    from ee.usage.schemas.events import UsageEvent
    from ee.usage.services.emitter import emit

    for item in report["records"]:
        if not item["credits"]:
            continue
        event_id = uuid5(key, f"authoring:{item['stage']}")
        emit(
            UsageEvent(
                event_id=str(event_id),
                org_id=str(job.organization_id),
                event_type=BillingEventType.HARNESS_AUTHORING,
                amount=item["credits"],
                timestamp=timestamp,
                properties={
                    "source": "rl_environment",
                    "source_id": str(job.id),
                    "harness_job_id": str(job.id),
                    **identity,
                    "workspace_id": str(job.workspace_id or ""),
                    "test_execution_id": str(job.test_execution_id or ""),
                    "phase": "authoring",
                    "authoring_stage": item["stage"],
                    "model": item["model"],
                    "input_tokens": item["tokens_in"],
                    "output_tokens": item["tokens_out"],
                    "cached_input_tokens": item["tokens_cached"],
                    "raw_cost_usd": item["cost_usd"],
                    "pricing_source": item["pricing_source"],
                },
            )
        )


SOURCE_WRITER_STAGE = "reviewed-append"


def _positive_finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed) or parsed <= 0:
        return None
    return parsed


def _source_generation_records(
    generation_id: Any,
    attempt_index: int,
    spend: dict[str, Any] | None,
    model: str,
    at: datetime | None = None,
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    seen_stages: set[str] = set()
    if isinstance(spend, dict) and isinstance(spend.get("stages"), list):
        for item in spend["stages"]:
            if not isinstance(item, dict):
                logger.error(
                    "source_writer_stage_invalid generation_id=%s attempt_index=%s",
                    generation_id,
                    attempt_index,
                )
                continue
            try:
                record = _authoring_stage_record(item, at=at)
            except HostedHarnessError as exc:
                logger.error(
                    "source_writer_stage_unpriced generation_id=%s attempt_index=%s code=%s",
                    generation_id,
                    attempt_index,
                    exc.code,
                )
                continue
            if record is None:
                continue
            stage = record["stage"]
            if stage in seen_stages:
                logger.error(
                    "source_writer_duplicate_stage generation_id=%s attempt_index=%s stage=%s",
                    generation_id,
                    attempt_index,
                    stage,
                )
                continue
            seen_stages.add(stage)
            records.append(record)
    if records:
        return records
    fallback_usd = _positive_finite_float(
        spend.get("total_usd") if isinstance(spend, dict) else None
    )
    if fallback_usd is not None:
        from agentic_eval.core_evals.run_prompt.model_pricing import (
            platform_model_cost,
        )

        # The writer prices its own total at the rates of the day it ran.
        raw_usd = platform_model_cost(model, fallback_usd, at)
        credits = rl_environment_credits_for_usd(raw_usd)
        pricing_source = "spend_total_usd"
    else:
        raw_usd = 0.0
        credits = max(1.0, rl_environment_credits_for_usd(0))
        pricing_source = "fallback"
    logger.warning(
        "source_writer_spend_fallback generation_id=%s attempt_index=%s "
        "pricing_source=%s raw_cost_usd=%s credits=%s",
        generation_id,
        attempt_index,
        pricing_source,
        raw_usd,
        credits,
    )
    return [
        {
            "stage": SOURCE_WRITER_STAGE,
            "model": str(model or "").strip() or "unknown",
            "tokens_in": 0,
            "tokens_out": 0,
            "tokens_cached": 0,
            "cost_usd": raw_usd,
            "credits": credits,
            "pricing_source": pricing_source,
        }
    ]


def record_source_generation_usage(
    generation: HarnessSourceScenarioGeneration,
    owner: HostedHarnessJob,
    *,
    attempt_index: int,
    spend: dict[str, Any] | None,
    model: str = "",
    executed: bool = True,
) -> dict[str, Any] | None:
    """Price one reviewed-source writer attempt, persist its report, and emit billing events."""
    if is_oss() or not executed:
        return None
    # One read of the clock prices the stages and dates their events.
    recorded_at = timezone.now()
    records = _source_generation_records(
        generation.id, attempt_index, spend, model, at=recorded_at
    )
    total_cost_usd = float(
        sum((Decimal(str(item["cost_usd"])) for item in records), Decimal(0))
    )
    total_credits = float(
        sum((Decimal(str(item["credits"])) for item in records), Decimal(0))
    )
    report: dict[str, Any] = json.loads(
        json.dumps(
            {
                "schema_version": "futureagi.harness-authoring-usage.v1",
                "attempt_index": attempt_index,
                "recorded_at": recorded_at.isoformat(),
                "records": records,
                "total_cost_usd": total_cost_usd,
                "total_credits": total_credits,
            },
            cls=DjangoJSONEncoder,
        )
    )
    with transaction.atomic():
        current = HarnessSourceScenarioGeneration.objects.select_for_update().get(
            pk=generation.pk
        )
        existing = list(current.usage_reports or [])
        prior = next(
            (
                entry
                for entry in existing
                if isinstance(entry, dict)
                and entry.get("attempt_index") == attempt_index
            ),
            None,
        )
        if prior is not None:
            report = prior
            emit_timestamp = (
                parse_datetime(str(prior.get("recorded_at") or "")) or recorded_at
            )
        else:
            existing.append(report)
            current.usage_reports = existing
            current.save(update_fields=["usage_reports"])
            emit_timestamp = recorded_at
    generation.usage_reports = current.usage_reports
    key = uuid5(
        UUID(str(generation.id)),
        f"source-generation-attempt:{attempt_index}",
    )
    identity = {
        "source_generation_id": str(generation.id),
        "source_review_id": str(generation.review_id),
        "attempt_index": str(attempt_index),
    }
    try:
        _emit_authoring_records(
            owner,
            report,
            key=key,
            timestamp=emit_timestamp,
            identity=identity,
        )
    except Exception:  # noqa: BLE001 - billing outages must never drop a writer result
        logger.exception(
            "source_generation_usage_emit_failed generation_id=%s attempt_index=%s",
            generation.id,
            attempt_index,
        )
    return report


_READING_PURPOSES = frozenset({"agent", "scan"})


def _reading_records(spend: dict, at: datetime | None = None) -> list[dict]:
    records = [
        record
        for item in spend.get("stages") or []
        if isinstance(item, dict) and (record := _authoring_stage_record(item, at=at))
    ]
    stages = [record["stage"] for record in records]
    if len(set(stages)) != len(stages):
        raise HostedHarnessError(
            "reading_usage_invalid", "Each reading stage must be reported once."
        )
    return records


def _log_uncharged_reading(
    *, subject_id, run_id, purpose, spend: dict, check_id=None
) -> None:
    """One line per reading while charging is off: what it would have been charged."""
    try:
        stages = [
            {
                "stage": record["stage"],
                "model": record["model"],
                "tokens_in": record["tokens_in"],
                "tokens_cached": record["tokens_cached"],
                "tokens_out": record["tokens_out"],
                "cost_usd": record["cost_usd"],
                "credits": record["credits"],
            }
            for record in _reading_records(spend)
        ]
        unpriced = ""
    except HostedHarnessError as exc:
        stages, unpriced = [], exc.code
    logger.info(
        "agent_reading_not_charged subject_id=%s purpose=%s run_id=%s check_id=%s "
        "unpriced=%s stages=%s",
        subject_id,
        purpose,
        run_id,
        check_id or "",
        unpriced,
        json.dumps(stages, cls=DjangoJSONEncoder),
    )


def _reading_event_id(subject_id, purpose: str, check_id, stage: str) -> str:
    """One charge per stage of one check of a subject: the same on every retry of a
    step inside the check, new when a new check starts. An agent's reading always
    has one: the background reading that stores a document passes its own workflow
    run, and a reading called outside a check takes a new id. Only a scan, which has
    none, names its subject alone."""
    name = (
        f"reading:{purpose}:check:{check_id}:{stage}"
        if check_id
        else f"reading:{purpose}:{stage}"
    )
    return str(uuid5(UUID(str(subject_id)), name))


def record_agent_reading_usage(
    *,
    organization_id,
    workspace_id,
    subject_id,
    run_id,
    purpose: str,
    spend: dict,
    check_id: str | None = None,
) -> dict | None:
    """Price the model stages of one reading of an agent (``purpose`` "agent", the
    subject its agent version) or one scan for agents ("scan", the subject its scan),
    and bill them like a build's authoring. Returns the priced report, or None when
    nothing was billed.

    Nothing is billed while HARNESS_AGENT_READING_CHARGE_ENABLED is off; one log
    line says what would have been. Each stage's charge is keyed by the subject, the
    purpose, the check (``check_id``, fixed when the check starts) and the stage,
    never the run: a retried step, which reads again under a new run id inside the
    same check, adds none, and a new check of the same version is its own charge.
    Without a check (a scan), every attempt at the subject's reading is one charge."""
    if purpose not in _READING_PURPOSES:
        raise ValueError(f"unknown reading purpose {purpose!r}")
    if is_oss() or not isinstance(spend, dict):
        return None
    if not settings.HARNESS_AGENT_READING_CHARGE_ENABLED:
        _log_uncharged_reading(
            subject_id=subject_id,
            run_id=run_id,
            purpose=purpose,
            spend=spend,
            check_id=check_id,
        )
        return None
    # One read of the clock prices every stage and dates every event.
    recorded_at = timezone.now()
    records = _reading_records(spend, at=recorded_at)
    if not records:
        return None
    report = {
        "schema_version": "futureagi.harness-authoring-usage.v1",
        "records": records,
    }
    from ee.usage.schemas.event_types import BillingEventType
    from ee.usage.schemas.events import UsageEvent
    from ee.usage.services.emitter import emit

    for item in records:
        if not item["credits"]:
            continue
        emit(
            UsageEvent(
                event_id=_reading_event_id(
                    subject_id, purpose, check_id, item["stage"]
                ),
                org_id=str(organization_id),
                event_type=BillingEventType.HARNESS_AUTHORING,
                amount=item["credits"],
                timestamp=recorded_at,
                properties={
                    "source": "agent_reading",
                    "source_id": str(subject_id),
                    "reading_run_id": str(run_id),
                    "reading_check_id": str(check_id or ""),
                    "reading_purpose": purpose,
                    "workspace_id": str(workspace_id or ""),
                    "phase": "reading",
                    "authoring_stage": item["stage"],
                    "model": item["model"],
                    "input_tokens": item["tokens_in"],
                    "output_tokens": item["tokens_out"],
                    "cached_input_tokens": item["tokens_cached"],
                    "raw_cost_usd": item["cost_usd"],
                    "pricing_source": item["pricing_source"],
                    "complete": spend.get("complete"),
                },
            )
        )
    return report


def replay_harness_usage(
    attempt: HostedHarnessAttempt,
    *,
    incremental: bool = False,
    force_full_replay: bool = False,
) -> None:
    try:
        from simulate.services.harness_failure_attribution import attribution_enabled
    except ModuleNotFoundError:

        def attribution_enabled() -> bool:
            return False

    current = HostedHarnessAttempt.no_workspace_objects.get(id=attempt.id)
    job = HostedHarnessJob.all_objects.only("payload").get(id=current.job_id)
    metadata = job.payload.get("metadata") or {}
    report = current.usage_report
    if report is None:
        report = (metadata.get(_REPORT_KEY) or {}).get(str(current.id))
    if report is not None:
        if not incremental or force_full_replay:
            emit_harness_usage(current, report)
        else:
            already_emitted = _get_emitted_record_ids(current.id)
            all_ids = [
                str(item["id"])
                for item in (report.get("records") or ())
                if isinstance(item, dict) and item.get("id")
            ]
            if already_emitted and all_ids:
                unemitted = frozenset(
                    rid for rid in all_ids if rid not in already_emitted
                )
                if unemitted:
                    emit_harness_usage(current, report, record_ids=unemitted)
            else:
                emit_harness_usage(current, report)
    flush_pending_sandbox_runtime_events(current.id)
    from simulate.services.harness_authoring_meter import (
        audit_guest_spend,
        replay_requests,
        scope_is_metered,
    )

    # Only this attempt's own key: a chat lease bound with attempt=current must not
    # drop the ledger bill of an attempt launched before metering.
    metered = scope_is_metered(f"attempt:{current.id}")
    if metered:
        replay_requests(attempt_id=current.id)
        if current.cleanup_verified_at is not None:
            audit_guest_spend(current)
    # Defer authoring usage only while a failed attempt is still in-flight (before
    # cleanup_verified_at) and awaiting attribution; once settled, never drop billing.
    authoring_deferred = (
        attribution_enabled()
        and (
            current.state == HostedHarnessAttempt.State.FAILED
            or current.terminal_stage == "failed"
        )
        and getattr(current, "failure_attribution", None) is None
        and current.cleanup_verified_at is None
    )
    if not metered and not metadata.get("simulation_only") and not authoring_deferred:
        authoring = current.authoring_usage_report
        if authoring is None:
            authoring = (metadata.get(_AUTHORING_REPORT_KEY) or {}).get(str(current.id))
        if authoring is not None:
            emit_harness_authoring_usage(current, authoring)
        elif current.cleanup_verified_at is not None:
            spend = ((metadata.get("harness_spend") or {}).get("attempts") or {}).get(
                str(current.attempt_number)
            )
            if spend is not None:
                try:
                    record_harness_authoring_usage(current, spend)
                except HostedHarnessError:
                    logger.exception(
                        "Authoring usage could not be finalized for attempt %s",
                        current.id,
                    )
    price_run(current.job_id)


# The stage name a builder turn run outside any attempt is priced and billed under.
BUILDER_TURN_STAGE = "builder-turn"


def bill_builder_turn(
    conversation_id: str,
    payload: dict,
    *,
    lease_scope: str = "",
    raise_on_error: bool = False,
) -> None:
    """Bill a builder chat turn run outside any attempt, priced as a build stage is.

    Such a turn runs in a chat sandbox of its own, so no attempt's ledger covers it. Every
    ending with usage bills it: success, interrupted and failed alike. One row per command
    message: a replayed ending finds the row and re-sends only that turn's event, which the
    consumer drops as counted. A rebuild's turn is metered on its nudge, and an ending with
    no usage records nothing.
    """
    # The fields a rebuild's turn is metered with, so both keep the same ones.
    from simulate.services.harness_versioning.rebuild import (
        _USAGE_FIELDS,
        nudge_for_command,
    )

    try:
        usage = payload.get("usage")
        command_id = payload.get("command_message_id")
        if not isinstance(usage, dict) or not command_id:
            return
        command = (
            HostedHarnessConversationMessage.no_workspace_objects.select_related(
                "conversation__job"
            )
            .filter(id=command_id, conversation_id=UUID(conversation_id))
            .first()
        )
        if command is None or nudge_for_command(command) is not None:
            return
        entry = {field: usage[field] for field in _USAGE_FIELDS if field in usage}
        if not entry:
            return
        job = command.conversation.job
        from simulate.services.harness_authoring_meter import scope_is_metered

        # The gateway meters a turn run under a scoped authoring key; only the key of
        # the lease that ran this turn decides, not some other chat on the same job.
        # Such a turn still gets its row, with no report: a redelivered ending or a
        # retry then finds the row and bills nothing from the guest's ledger.
        metered = bool(lease_scope) and scope_is_metered(lease_scope)
        report = None
        with transaction.atomic():
            turn, created = (
                HostedHarnessBuilderTurnUsage.no_workspace_objects.get_or_create(
                    command_message=command,
                    defaults={
                        "job": job,
                        "organization_id": job.organization_id,
                        "workspace_id": job.workspace_id,
                        "outcome": str(payload.get("outcome") or "")[:16],
                        "usage": entry,
                    },
                )
            )
            if metered:
                return
            if created:
                turn.report = _builder_turn_report(turn)
                if turn.report is not None:
                    turn.save(update_fields=["report", "updated_at"])
            report = turn.report
            if report is not None:
                transaction.on_commit(lambda: emit_builder_turn_usage(turn, report))
        if report is not None and job.fix_run_id is not None:
            price_run(job.id)
    except Exception:  # noqa: BLE001 - billing must never fail the guest's event delivery
        logger.exception(
            "builder turn usage could not be billed conversation=%s", conversation_id
        )
        if raise_on_error:
            raise
        from simulate.tasks.hosted_harness_usage import schedule_builder_turn_billing

        schedule_builder_turn_billing(conversation_id, payload, lease_scope=lease_scope)


def _builder_turn_report(turn: HostedHarnessBuilderTurnUsage) -> dict | None:
    """The turn priced as one build stage, or None when it bills nothing."""
    if is_oss():
        return None
    usage = turn.usage
    if not isinstance(usage.get("models") or [], list):
        logger.error(
            "builder turn usage has malformed models command=%s",
            turn.command_message_id,
        )
        return None
    try:
        record = _authoring_stage_record(
            {
                "stage": BUILDER_TURN_STAGE,
                "tokens_in": usage.get("tokens_in", 0),
                "tokens_out": usage.get("tokens_out", 0),
                "tokens_cached": usage.get("tokens_cached", 0),
                "models": usage.get("models") or [],
            },
            at=turn.created_at,
        )
    except HostedHarnessError as exc:
        # As a build stage that cannot be priced: the usage is kept, nothing is billed.
        logger.error(
            "builder turn could not be priced command=%s: %s",
            turn.command_message_id,
            exc,
        )
        return None
    if record is None:
        if float(usage.get("usd") or 0.0) > 0:
            logger.error(
                "builder turn spent but reported no tokens command=%s usd=%s",
                turn.command_message_id,
                usage.get("usd"),
            )
        return None
    return {
        "schema_version": "futureagi.harness-authoring-usage.v1",
        "records": [record],
    }


def emit_builder_turn_usage(turn: HostedHarnessBuilderTurnUsage, report: dict) -> None:
    _emit_authoring_records(
        turn.job,
        report,
        key=UUID(str(turn.command_message_id)),
        timestamp=turn.created_at,
        identity={
            "command_message_id": str(turn.command_message_id),
            "turn_outcome": turn.outcome,
        },
    )


def is_cloud_billing_active() -> bool:
    """Whether cloud AI credit estimates apply in this deployment."""
    if is_oss():
        return False
    try:
        from ee.usage.deployment import DeploymentMode
    except ImportError:
        return False
    return bool(DeploymentMode.is_cloud())


SANDBOX_FINAL_TICK_GRACE_SECONDS = 120

_V2_FALLBACK_UNIT_USD: dict[str, Decimal] = {
    "rl_environment_model_usd": Decimal("1"),
    "sandbox_vcpu_hours": Decimal("0.030"),
    "sandbox_ram_gib_hours": Decimal("0.008"),
    "sandbox_vcpu_seconds": Decimal("0.030") / Decimal("3600"),
    "sandbox_ram_gib_seconds": Decimal("0.008") / Decimal("3600"),
}


def billed_ai_usd(usd: Decimal, org_id: Any = None) -> Decimal:
    """What a model call bills the organization, in US dollars: its cost as the billing
    configuration and the organization's plan rate AI usage."""
    if is_oss():
        return usd
    from ee.usage.services.config import BillingConfig
    from ee.usage.services.plan_credits import billed_credits

    # What a call that cost $1 bills, in credits of $0.01.
    per_dollar = billed_credits(
        org_id,
        float(BillingConfig.get().get_ai_cost_markup() * 100),
        properties={"raw_cost_usd": 1},
    )
    return usd * Decimal(str(per_dollar)) / 100


def emit_rl_environment_model_usage(
    org_id: Any,
    provider_cost_usd: Decimal | float | int,
    *,
    event_id: str | None = None,
    workspace_id: Any = None,
    harness_job_id: Any = None,
    attempt_id: Any = None,
    properties: dict[str, Any] | None = None,
) -> bool:
    """Emit RL environment model provider cost in micros for billing catalog rating."""
    if is_oss():
        return False
    cost_usd = Decimal(str(provider_cost_usd or 0))
    micros = int((cost_usd * Decimal("1000000")).quantize(Decimal("1")))
    if micros <= 0:
        return False
    from ee.usage.schemas.events import UsageEvent
    from ee.usage.services.emitter import emit

    payload_props: dict[str, Any] = {
        "source": "rl_environment",
        "workspace_id": str(workspace_id or ""),
        "harness_job_id": str(harness_job_id or ""),
        "attempt_id": str(attempt_id or ""),
        **(properties or {}),
    }
    emit(
        UsageEvent(
            event_id=event_id
            or str(uuid5(UUID(str(attempt_id or org_id)), f"rl-model:{micros}")),
            org_id=str(org_id),
            event_type="rl_environment_model_micros",
            amount=micros,
            timestamp=timezone.now(),
            properties=payload_props,
        )
    )
    return True


def _paid_unit_usd(config, dimension: str) -> Decimal:
    """The first price a dimension charges past its free tiers (with V2 sandbox/RL fallbacks)."""
    legacy = next(
        (
            tier.price_per_unit
            for tier in config.get_pricing_tiers(dimension)
            if tier.price_per_unit > 0
        ),
        Decimal(0),
    )
    if legacy > 0:
        return legacy
    return _V2_FALLBACK_UNIT_USD.get(dimension, Decimal(0))


def _is_run_job(job: HostedHarnessJob) -> bool:
    if job.environment_id is not None or job.fix_run_id is not None:
        return True
    metadata = (job.payload or {}).get("metadata") or {}
    return bool(metadata.get("simulation_only"))


def sandbox_compute_usage(job: HostedHarnessJob) -> dict[str, Decimal]:
    """Sum billable sandbox compute usage (seconds, vCPU-hours, GiB-hours) across all attempts."""
    total_seconds = Decimal("0")
    total_vcpu_hours = Decimal("0")
    total_ram_gib_hours = Decimal("0")
    attempts = list(
        HostedHarnessAttempt.no_workspace_objects.filter(job_id=job.id).select_related(
            "job"
        )
    )
    for attempt in attempts:
        obs = (
            attempt.sandbox_runtime if isinstance(attempt.sandbox_runtime, dict) else {}
        )
        if not obs:
            continue
        secs_raw = obs.get("billable_seconds")
        if secs_raw is None:
            secs_raw = obs.get("billed_seconds")
        if secs_raw is None:
            secs_raw = obs.get("seconds")
        secs = max(Decimal("0"), Decimal(str(secs_raw or 0)))
        if secs <= 0:
            continue
        vcpus, ram_gib = _resolve_attempt_sandbox_resources(attempt)
        hours = secs / Decimal("3600")
        total_seconds += secs
        total_vcpu_hours += hours * vcpus
        total_ram_gib_hours += hours * ram_gib
    return {
        "sandbox_seconds": total_seconds.quantize(Decimal("0.000001")),
        "sandbox_vcpu_hours": total_vcpu_hours.quantize(Decimal("0.000001")),
        "sandbox_ram_gib_hours": total_ram_gib_hours.quantize(Decimal("0.000001")),
    }


def sandbox_compute_usd(
    job: HostedHarnessJob,
    *,
    org_id: str | None = None,
    config: Any | None = None,
) -> tuple[Decimal, dict[str, Decimal]]:
    """Price hosted sandbox compute at active V2 catalog rates ($0.030/vCPU-hr + $0.008/GiB-hr)."""
    usage = sandbox_compute_usage(job)
    if is_oss():
        return Decimal("0.0000"), usage
    resolved_org = org_id if org_id is not None else _job_org_id(job)
    vcpu_rate, ram_rate = hosted_sandbox_rates_usd(org_id=resolved_org, config=config)
    usd = (
        usage["sandbox_vcpu_hours"] * vcpu_rate
        + usage["sandbox_ram_gib_hours"] * ram_rate
    ).quantize(Decimal("0.0001"))
    return usd, usage


def rated_run_cost(
    job: HostedHarnessJob,
    *,
    config: Any | None = None,
    provisional: bool = False,
) -> dict[str, Any]:
    """Single shared rated run-cost helper including text/voice simulation,
    hosted sandbox compute, and evaluations."""
    eval_usd = (job.fix_eval_cost_usd or Decimal(0)).quantize(Decimal("0.0001"))
    if is_oss():
        return {
            "sim_only_usd": Decimal("0.0000"),
            "sandbox_usd": Decimal("0.0000"),
            "sim_usd": Decimal("0.0000"),
            "eval_usd": eval_usd,
            "total_usd": eval_usd,
            "sandbox_usage": sandbox_compute_usage(job),
        }
    org_id = _job_org_id(job)
    sandbox_usd, sbx_usage = sandbox_compute_usd(job, org_id=org_id, config=config)
    if provisional:
        raw_usage = provisional_sim_usage(job)
        sim_only_usd = (
            raw_usage["text_sim_tokens"]
            * dimension_unit_usd("text_sim_tokens", org_id=org_id, config=config)
            + raw_usage["voice_sim_minutes"]
            * dimension_unit_usd("voice_sim_minutes", org_id=org_id, config=config)
        ).quantize(Decimal("0.0001"))
    else:
        used = harness_consumption(job) or {}
        base = (
            Decimal(str(used.get("ai_credits") or 0)) * Decimal("0.01")
            if job.fix_run_id is not None
            else Decimal(0)
        )
        sim_only_usd = sum(
            (
                Decimal(str(used.get(dimension) or 0))
                * dimension_unit_usd(dimension, org_id=org_id, config=config)
                for dimension in ("text_sim_tokens", "voice_sim_minutes")
            ),
            base,
        ).quantize(Decimal("0.0001"))
    sim_usd = (sim_only_usd + sandbox_usd).quantize(Decimal("0.0001"))
    total_usd = (sim_usd + eval_usd).quantize(Decimal("0.0001"))
    return {
        "sim_only_usd": sim_only_usd,
        "sandbox_usd": sandbox_usd,
        "sim_usd": sim_usd,
        "eval_usd": eval_usd,
        "total_usd": total_usd,
        "sandbox_usage": sbx_usage,
    }


def _compute_run_sim_usd(job: HostedHarnessJob) -> Decimal | None:
    """Compute list-rate simulation + sandbox compute spend for ``job`` without mutating the DB."""
    if is_oss() or not _is_run_job(job):
        return None
    sim_usd = rated_run_cost(job, provisional=False)["sim_usd"]
    return Decimal(sim_usd) if sim_usd is not None else None


def price_run(job_id: Any) -> Decimal | None:
    """Compute and store list-rate simulation spend on ``fix_cost_usd`` for a run job.

    Locks the job row before computing spend so concurrent finalizers cannot write a
    stale snapshot. When ``cost_final_at`` is already set and late simulation usage
    changes ``fix_cost_usd``, stamps ``cost_adjusted_at`` without modifying ``final_usd``.
    """
    if is_oss():
        return None
    with transaction.atomic():
        job = (
            HostedHarnessJob._base_manager.select_for_update(of=("self",))
            .filter(id=job_id)
            .first()
        )
        if job is None:
            return None
        usd = _compute_run_sim_usd(job)
        if usd is None:
            return None
        if job.cost_final_at is not None:
            if usd != job.fix_cost_usd:
                job.fix_cost_usd = usd
                job.cost_adjusted_at = timezone.now()
                job.save(
                    update_fields=["fix_cost_usd", "cost_adjusted_at", "updated_at"]
                )
            return usd
        if usd != job.fix_cost_usd:
            job.fix_cost_usd = usd
            job.save(update_fields=["fix_cost_usd", "updated_at"])
        return usd


def finalize_run_cost(job_id: Any) -> bool:
    """Mark a hosted run's cost final once every attempt is sealed and grading has settled.

    Idempotent across both callers (`seal_hosted_harness_usage` and `settle_run`): whichever
    finishes last locks `final_usd` and stamps `cost_final_at`. Spend is computed under the
    row lock so racing callers cannot overwrite finalized cost with a stale snapshot. If
    late simulation usage changes `fix_cost_usd` after `cost_final_at` is already set,
    `cost_adjusted_at` is stamped without overwriting `final_usd`.
    """
    if is_oss():
        return False
    cloud_billing = is_cloud_billing_active()
    with transaction.atomic():
        job = (
            HostedHarnessJob._base_manager.select_for_update(of=("self",))
            .select_related("test_execution")
            .filter(id=job_id)
            .first()
        )
        if job is None or not _is_run_job(job):
            return False
        if not cloud_billing and job.fix_run_id is None:
            return False
        try:
            with transaction.atomic():
                sim_usd = _compute_run_sim_usd(job)
        except Exception:
            logger.exception("run_cost_finalize_pricing_failed job_id=%s", job_id)
            return False
        if sim_usd is None:
            return False
        if not cloud_billing:
            if sim_usd != job.fix_cost_usd:
                job.fix_cost_usd = sim_usd
                job.save(update_fields=["fix_cost_usd", "updated_at"])
            return False

        attempt_ids = list(
            HostedHarnessAttempt.no_workspace_objects.filter(job_id=job.id).values_list(
                "id", flat=True
            )
        )
        all_attempts_sealed = not attempt_ids or (
            HostedHarnessCleanupReceipt.no_workspace_objects.filter(
                attempt_id__in=attempt_ids,
                details__usage_sealed_at__isnull=False,
            ).count()
            >= len(attempt_ids)
        )
        execution_settled = (
            job.test_execution_id is None
            or job.test_execution is None
            or job.test_execution.status in _SETTLED_EXECUTION_STATUSES
        )
        ready_to_finalize = (
            job.state in _TERMINAL_JOB_STATES
            and execution_settled
            and all_attempts_sealed
        )

        now = timezone.now()
        eval_usd = (job.fix_eval_cost_usd or Decimal(0)).quantize(Decimal("0.0001"))
        if job.cost_final_at is None:
            if not ready_to_finalize:
                if sim_usd != job.fix_cost_usd:
                    job.fix_cost_usd = sim_usd
                    job.save(update_fields=["fix_cost_usd", "updated_at"])
                return False
            job.fix_cost_usd = sim_usd
            job.final_usd = (sim_usd + eval_usd).quantize(Decimal("0.0001"))
            job.cost_final_at = now
            job.cost_adjusted_at = None
            job.save(
                update_fields=[
                    "fix_cost_usd",
                    "final_usd",
                    "cost_final_at",
                    "cost_adjusted_at",
                    "updated_at",
                ]
            )
            return True
        if not ready_to_finalize:
            return False
        if sim_usd != job.fix_cost_usd:
            job.fix_cost_usd = sim_usd
            job.cost_adjusted_at = now
            job.save(update_fields=["fix_cost_usd", "cost_adjusted_at", "updated_at"])
            return True
        return False


def finalize_native_run_cost(test_execution_id: Any) -> bool:
    """Finalize cost snapshot for a settled native (non-hosted) run."""
    if not is_cloud_billing_active() or not test_execution_id:
        return False
    if HostedHarnessJob._base_manager.filter(
        test_execution_id=test_execution_id
    ).exists():
        return False

    with transaction.atomic():
        execution = (
            TestExecution.no_workspace_objects.select_for_update()
            .filter(id=test_execution_id)
            .first()
        )
        if execution is None or execution.status not in _SETTLED_EXECUTION_STATUSES:
            return False
        metadata = dict(execution.execution_metadata or {})
        budget = metadata.get(NATIVE_RUN_BUDGET_KEY)
        if not isinstance(budget, dict):
            return False
        try:
            with transaction.atomic():
                sim_usd, _ = native_sim_usd(execution.id)
        except Exception:
            logger.exception(
                "native_run_cost_finalize_pricing_failed test_execution_id=%s",
                test_execution_id,
            )
            return False
        budget = dict(budget)
        now = timezone.now()
        eval_usd = Decimal(str(budget.get("eval_cost_usd") or "0")).quantize(
            Decimal("0.0001")
        )
        if not budget.get("cost_final_at"):
            budget["sim_cost_usd"] = str(sim_usd)
            budget["final_usd"] = str((sim_usd + eval_usd).quantize(Decimal("0.0001")))
            budget["cost_final_at"] = now.isoformat()
            budget["cost_adjusted_at"] = None
            metadata[NATIVE_RUN_BUDGET_KEY] = budget
            execution.execution_metadata = metadata
            execution.save(update_fields=["execution_metadata", "updated_at"])
            return True
        prev_sim = Decimal(str(budget.get("sim_cost_usd") or "0")).quantize(
            Decimal("0.0001")
        )
        if sim_usd != prev_sim:
            budget["sim_cost_usd"] = str(sim_usd)
            budget["cost_adjusted_at"] = now.isoformat()
            metadata[NATIVE_RUN_BUDGET_KEY] = budget
            execution.execution_metadata = metadata
            execution.save(update_fields=["execution_metadata", "updated_at"])
            return True
        return False


def finalize_run_cost_for_execution(test_execution_id: Any) -> bool:
    """Finalize cost for whichever run backing `test_execution_id` (hosted or native)."""
    job_id = (
        HostedHarnessJob._base_manager.filter(test_execution_id=test_execution_id)
        .values_list("id", flat=True)
        .first()
    )
    if job_id is not None:
        return finalize_run_cost(job_id)
    return finalize_native_run_cost(test_execution_id)


def builder_turn_credit_totals(job_ids: list[UUID]) -> dict[UUID, float]:
    # Expand the frozen records in Postgres; only one total per job leaves the DB.
    record_sum = RawSQL(
        "(SELECT COALESCE(SUM((record->>'credits')::numeric), 0) "
        "FROM jsonb_array_elements(report->'records') AS record)",
        (),
        output_field=FloatField(),
    )
    return dict(
        HostedHarnessBuilderTurnUsage.no_workspace_objects.filter(
            job_id__in=job_ids, report__isnull=False
        )
        .order_by()
        .values("job_id")
        .annotate(total=Sum(record_sum))
        .values_list("job_id", "total")
    )


def harness_consumption(
    job: HostedHarnessJob, *, turn_totals: dict[UUID, float] | None = None
) -> dict | None:
    metadata = job.payload.get("metadata") or {}
    legacy_reports = metadata.get(_REPORT_KEY) or {}
    legacy_authoring_reports = metadata.get(_AUTHORING_REPORT_KEY) or {}
    legacy_runtimes = metadata.get("sandbox_runtime") or {}
    authoring_spend = (
        {}
        if metadata.get("simulation_only")
        else (metadata.get("harness_spend") or {}).get("attempts") or {}
    )
    attempts = {str(attempt.id): attempt for attempt in job.attempts.all()}
    from simulate.services.harness_authoring_meter import consumption_for

    metered_ids, meter_credits = consumption_for(job.id)
    authoring_spend = {
        number: spend
        for number, spend in authoring_spend.items()
        if not any(
            str(attempt.attempt_number) == number and attempt_id in metered_ids
            for attempt_id, attempt in attempts.items()
        )
    }
    reports = {
        attempt_id: (
            attempt.usage_report
            if attempt.usage_report is not None
            else legacy_reports.get(attempt_id)
        )
        for attempt_id, attempt in attempts.items()
        if attempt.usage_report is not None or attempt_id in legacy_reports
    }
    authoring_reports = {
        attempt_id: (
            attempt.authoring_usage_report
            if attempt.authoring_usage_report is not None
            else legacy_authoring_reports.get(attempt_id)
        )
        for attempt_id, attempt in attempts.items()
        if attempt_id not in metered_ids
        and not metadata.get("simulation_only")
        and (
            attempt.authoring_usage_report is not None
            or attempt_id in legacy_authoring_reports
        )
    }
    runtimes = {
        attempt_id: (
            attempt.sandbox_runtime
            if _has_runtime_observation(attempt.sandbox_runtime)
            else legacy_runtimes.get(attempt_id)
        )
        for attempt_id, attempt in attempts.items()
        if _has_runtime_observation(attempt.sandbox_runtime)
        or attempt_id in legacy_runtimes
    }
    # Builder turns after a build, each billed on its own outside any attempt: a selected
    # run's chat turn is billed too, so it is counted too.
    if turn_totals is None:
        turn_totals = builder_turn_credit_totals([job.id])
    turn_credits = turn_totals.get(job.id)
    if (
        not reports
        and not authoring_reports
        and not runtimes
        and not authoring_spend
        and turn_credits is None
        and meter_credits is None
        and not metered_ids
    ):
        return None

    consumption: dict[str, Any] = {
        "text_sim_tokens": 0,
        "voice_sim_minutes": 0,
        "ai_credits": 0,
    }
    receipts_by_attempt: dict[str, list[Any]] = {}
    if reports:
        from simulate.models import HostedHarnessReceipt

        for receipt in (
            HostedHarnessReceipt.no_workspace_objects.filter(
                attempt_id__in=[attempts[aid].id for aid in reports]
            )
            .select_related("scenario", "execution")
            .only(
                "id",
                "attempt_id",
                "execution_id",
                "scenario_id",
                "status",
                "body",
                "execution__execution_key",
                "scenario__scenario_key",
            )
        ):
            receipts_by_attempt.setdefault(str(receipt.attempt_id), []).append(receipt)
    for attempt_id, report in reports.items():
        attempt = attempts[attempt_id]
        for item in _billable_records(
            attempt,
            report,
            prefetched_receipts=receipts_by_attempt.get(attempt_id, ()),
        ):
            dimension = (
                "text_sim_tokens"
                if item["action"] == "text_call"
                else "voice_sim_minutes"
            )
            consumption[dimension] += item["amount"]
    authored_credits: float = sum(
        record["credits"]
        for report in authoring_reports.values()
        for record in report["records"]
    )
    consumption["ai_credits"] = (
        (turn_credits or 0) + authored_credits + (meter_credits or 0)
    )
    authoring_estimate_unavailable = False
    if authoring_spend and not is_oss():
        for attempt_id, attempt in attempts.items():
            if attempt_id in authoring_reports:
                continue
            spend = authoring_spend.get(str(attempt.attempt_number)) or {}
            records, errors = priced_authoring_records(spend, at=attempt.created_at)
            consumption["ai_credits"] += sum(record["credits"] for record in records)
            if errors:
                logger.warning(
                    "Authoring credit estimate unavailable for job %s", job.id
                )
                authoring_estimate_unavailable = True
    if authoring_estimate_unavailable or (metered_ids and meter_credits is None):
        consumption["ai_credits"] = None
    consumption["sandbox_seconds"] = sum(
        observation.get("seconds", 0.0)
        for observation in runtimes.values()
        if observation is not None
    )
    return consumption


def _has_runtime_observation(runtime: Any) -> bool:
    return isinstance(runtime, dict) and "seconds" in runtime


def _is_platform_infra_failure(attempt: HostedHarnessAttempt) -> bool:
    """Return True when the attempt ended due to a platform/infra failure (billed $0)."""
    tf = getattr(attempt, "terminal_failure", None)
    if isinstance(tf, dict) and str(tf.get("domain") or "").strip().lower() in (
        "platform",
        "infra",
        "infrastructure",
    ):
        return True
    attr = str(getattr(attempt, "failure_attribution", None) or "").strip().lower()
    if attr in ("platform", "infra", "infrastructure"):
        return True
    return False


def _resolve_attempt_sandbox_resources(
    attempt: HostedHarnessAttempt,
    *,
    vcpus: Decimal | float | int | None = None,
    ram_gib: Decimal | float | int | None = None,
) -> tuple[Decimal, Decimal]:
    """Resolve active sandbox vCPU and RAM GiB allotment for metering.

    Resolution order (never guesses a hardcoded 2 vCPU / 4 GiB default):
    1. Explicit ``vcpus`` / ``ram_gib`` passed at launch (from ``capacity``).
    2. Persisted ``billed_vcpus`` / ``billed_ram_gib`` stored on ``attempt.sandbox_runtime``.
    3. ``configured_capacity(job.payload)`` (default 4 vCPU / 8 GiB, profile, or clamped shape).
    """
    observation = (
        attempt.sandbox_runtime if isinstance(attempt.sandbox_runtime, dict) else {}
    )
    eff_vcpus: Decimal | None = Decimal(str(vcpus)) if vcpus is not None else None
    eff_ram: Decimal | None = Decimal(str(ram_gib)) if ram_gib is not None else None

    if eff_vcpus is None and observation.get("billed_vcpus") is not None:
        eff_vcpus = Decimal(str(observation["billed_vcpus"]))
    if eff_ram is None and observation.get("billed_ram_gib") is not None:
        eff_ram = Decimal(str(observation["billed_ram_gib"]))

    if eff_vcpus is None or eff_ram is None:
        payload = getattr(getattr(attempt, "job", None), "payload", None) or {}
        if isinstance(payload, dict):
            from simulate.services.harness_capacity import configured_capacity

            try:
                cap = configured_capacity(payload)
                if eff_vcpus is None:
                    eff_vcpus = Decimal(str(cap.cpu_units))
                if eff_ram is None:
                    eff_ram = Decimal(str(cap.memory_mb)) / Decimal("1024")
            except Exception:
                sbx_cfg = payload.get("sandbox")
                if isinstance(sbx_cfg, dict):
                    if eff_vcpus is None and sbx_cfg.get("vcpus") is not None:
                        eff_vcpus = Decimal(str(sbx_cfg["vcpus"]))
                    if eff_ram is None and sbx_cfg.get("ram_gib") is not None:
                        eff_ram = Decimal(str(sbx_cfg["ram_gib"]))
                if eff_vcpus is None or eff_ram is None:
                    raise

    if eff_vcpus is None or eff_ram is None:
        raise ValueError(f"Unable to resolve sandbox capacity for attempt {attempt.id}")
    return max(Decimal("0"), eff_vcpus), max(Decimal("0"), eff_ram)


def _emit_sandbox_runtime_delta(
    attempt: HostedHarnessAttempt,
    *,
    delta_seconds: float,
    billed_start_seconds: float | None = None,
    billed_end_seconds: float,
    vcpus: Decimal,
    ram_gib: Decimal,
    now: datetime,
) -> bool:
    """Emit idempotent Pricing V2 sandbox_vcpu_seconds and sandbox_ram_gib_seconds events
    keyed on fixed ``[start_ms, end_ms]`` interval boundaries.

    Returns True only when every required event was delivered (never returns True when
    ``emit()`` explicitly reports delivery disabled or Redis failure).
    """
    if delta_seconds <= 0 or not is_cloud_billing_active():
        return False
    job = getattr(attempt, "job", None)
    org_id = getattr(job, "organization_id", None)
    if job is None or not org_id:
        return False
    try:
        from ee.usage.schemas.event_types import V2BillingEventType
        from ee.usage.schemas.events import UsageEvent
        from ee.usage.services.emitter import emit_with_ack
    except ImportError:
        return False

    delta_dec = Decimal(str(delta_seconds))
    start_ms = (
        int(round(billed_start_seconds * 1000))
        if billed_start_seconds is not None
        else max(0, int(round((billed_end_seconds - delta_seconds) * 1000)))
    )
    end_ms = int(round(billed_end_seconds * 1000))
    interval_key = f"{start_ms}:{end_ms}"
    attempt_uuid = UUID(str(attempt.id))
    base_props = {
        "source": "rl_environment_sandbox",
        "source_id": str(job.id),
        "harness_job_id": str(job.id),
        "attempt_id": str(attempt.id),
        "workspace_id": str(getattr(job, "workspace_id", "") or ""),
        "interval_start_ms": start_ms,
        "interval_end_ms": end_ms,
        "active_seconds": round(delta_seconds, 6),
        "vcpus": float(vcpus),
        "ram_gib": float(ram_gib),
    }
    vcpu_seconds = float((delta_dec * vcpus).quantize(Decimal("0.000001")))
    ram_gib_seconds = float((delta_dec * ram_gib).quantize(Decimal("0.000001")))
    delivered_any = False
    if vcpu_seconds > 0:
        res = emit_with_ack(
            UsageEvent(
                event_id=str(
                    uuid5(attempt_uuid, f"sandbox_vcpu_seconds:{interval_key}")
                ),
                org_id=str(org_id),
                event_type=V2BillingEventType.SANDBOX_VCPU_SECONDS.value,
                amount=vcpu_seconds,
                timestamp=now,
                properties=base_props,
            )
        )
        if res is False:
            return False
        delivered_any = True
    if ram_gib_seconds > 0:
        res = emit_with_ack(
            UsageEvent(
                event_id=str(
                    uuid5(attempt_uuid, f"sandbox_ram_gib_seconds:{interval_key}")
                ),
                org_id=str(org_id),
                event_type=V2BillingEventType.SANDBOX_RAM_GIB_SECONDS.value,
                amount=ram_gib_seconds,
                timestamp=now,
                properties=base_props,
            )
        )
        if res is False:
            return False
        delivered_any = True
    return delivered_any


def flush_pending_sandbox_runtime_events(attempt_id: Any) -> int:
    """Post-commit outbox flusher for pending sandbox compute intervals.

    Runs outside any outer DB transaction so a rolled-back transaction never emits
    Redis usage events, and advances ``billed_seconds`` only after delivery succeeds.
    """
    if not is_cloud_billing_active():
        return 0
    attempt = (
        HostedHarnessAttempt.no_workspace_objects.select_related("job")
        .defer("job__payload")
        .filter(id=attempt_id)
        .first()
    )
    if attempt is None:
        return 0
    obs = dict(attempt.sandbox_runtime or {})
    pending = list(obs.get("pending_billing_intervals") or [])
    if not pending:
        return 0

    delivered_keys: set[tuple[int, int]] = set()
    max_delivered_end_ms = int(round(float(obs.get("billed_seconds") or 0.0) * 1000))
    now = timezone.now()
    for item in pending:
        start_ms = int(item["start_ms"])
        end_ms = int(item["end_ms"])
        delta_s = float(item["delta_seconds"])
        vcpus = Decimal(str(item["vcpus"]))
        ram_gib = Decimal(str(item["ram_gib"]))
        ok = _emit_sandbox_runtime_delta(
            attempt,
            delta_seconds=delta_s,
            billed_start_seconds=start_ms / 1000.0,
            billed_end_seconds=end_ms / 1000.0,
            vcpus=vcpus,
            ram_gib=ram_gib,
            now=now,
        )
        if ok:
            delivered_keys.add((start_ms, end_ms))
            if end_ms > max_delivered_end_ms:
                max_delivered_end_ms = end_ms
        else:
            break

    if not delivered_keys:
        return 0

    with transaction.atomic():
        locked = HostedHarnessAttempt.no_workspace_objects.select_for_update().get(
            id=attempt_id
        )
        locked_obs = dict(locked.sandbox_runtime or {})
        remaining = [
            it
            for it in (locked_obs.get("pending_billing_intervals") or [])
            if (int(it["start_ms"]), int(it["end_ms"])) not in delivered_keys
        ]
        locked_obs["pending_billing_intervals"] = remaining
        prev_billed = float(locked_obs.get("billed_seconds") or 0.0)
        locked_obs["billed_seconds"] = max(prev_billed, max_delivered_end_ms / 1000.0)
        locked.sandbox_runtime = locked_obs
        locked.save(update_fields=["sandbox_runtime", "updated_at"])
    return len(delivered_keys)


def has_unsent_sandbox_runtime(attempt_id: Any) -> bool:
    """Whether intervals of the attempt still wait to be sent by a worker that can send."""
    if not is_cloud_billing_active() or not settings.USAGE_EVENTS_ENABLED:
        return False
    runtime = (
        HostedHarnessAttempt.no_workspace_objects.filter(id=attempt_id)
        .values_list("sandbox_runtime", flat=True)
        .first()
    )
    return bool((runtime or {}).get("pending_billing_intervals"))


def _cancel_sandbox_workflow_after_credit_cap(job_id: str) -> None:
    """Deliver workflow cancellation signal after the run credit cap is hit, with
    direct gateway cancel fallback so the running sandbox is actually stopped."""
    from simulate.services.hosted_harness import RUN_CREDIT_LIMIT_CANCEL_REASON

    try:
        from simulate.temporal.client import cancel_hosted_harness_gateway_workflow

        cancel_hosted_harness_gateway_workflow(str(job_id))
    except Exception:
        logger.exception("sandbox_credit_cap_workflow_cancel_failed job_id=%s", job_id)
        try:
            job = (
                HostedHarnessJob.no_workspace_objects.defer("payload")
                .filter(id=job_id)
                .first()
            )
            if job is None:
                return
            from simulate.services.hosted_harness_gateway import HostedHarnessGateway

            HostedHarnessGateway(require_provider=False).cancel(
                job, reason=RUN_CREDIT_LIMIT_CANCEL_REASON
            )
        except Exception:
            logger.exception(
                "sandbox_credit_cap_gateway_cancel_fallback_failed job_id=%s", job_id
            )


def _enforce_run_credit_cap_after_sandbox_tick(job_id: Any, now: datetime) -> bool:
    """Re-check ``max_credits`` after sandbox compute accrues; stop the run when reached.

    On a legacy V1 plan sandbox time costs nothing, so a tick never stops the run:
    ``check_harness_usage`` refuses its next call at the limit and calls in progress
    finish. A plan that cannot be read now is checked again on the next tick.

    A run whose spend cannot be priced is stopped too, as ``usage_check_failed``,
    which Resume accepts. One that has ended by itself keeps its result.
    """
    if not is_cloud_billing_active():
        return False
    from simulate.services.hosted_harness import (
        RUN_CREDIT_LIMIT_CANCEL_REASON,
        validate_cancellation_reason,
    )

    validate_cancellation_reason(RUN_CREDIT_LIMIT_CANCEL_REASON)
    with transaction.atomic():
        job = HostedHarnessJob.no_workspace_objects.select_for_update().get(id=job_id)
        max_credits = job_dollar_cap(job)
        if max_credits is None:
            return False
        if not _org_uses_v2_pricing(_job_org_id(job), if_unknown=False):
            return False
        try:
            with transaction.atomic():
                sim_usd, _ = provisional_sim_usd(job)
                eval_usd = (job.fix_eval_cost_usd or Decimal(0)).quantize(
                    Decimal("0.0001")
                )
                hold_usd = pending_eval_hold_usd(job)
                spent_credits = credits_of(sim_usd + eval_usd)
                projected_credits = credits_of(sim_usd + eval_usd + hold_usd)
        except Exception:
            logger.exception("sandbox_tick_cap_check_failed job_id=%s", job.id)
            if HostedHarnessAttempt.no_workspace_objects.filter(
                job=job,
                attempt_number=job.current_attempt_number,
                terminal_event_received=True,
            ).exists():
                return False
            refusal = {
                "allowed": False,
                "error_code": "usage_check_failed",
                "reason": "Unable to verify run credit limit right now.",
            }
        else:
            refusal = {
                "allowed": False,
                "error_code": "RUN_CREDIT_LIMIT",
                "reason": f"This run reached its limit of {max_credits} credits.",
                "current_usage": spent_credits,
                "limit": float(max_credits),
            }
        limit_reached = refusal["error_code"] == "RUN_CREDIT_LIMIT"
        if limit_reached and projected_credits < max_credits:
            tick_update_fields: list[str] = []
            if job.limit_reached_at is not None:
                job.limit_reached_at = None
                tick_update_fields.append("limit_reached_at")
            tick_metadata = dict((job.payload or {}).get("metadata") or {})
            usage_limit_entry = tick_metadata.get("usage_limit")
            if (
                isinstance(usage_limit_entry, dict)
                and usage_limit_entry.get("error_code") == "RUN_CREDIT_LIMIT"
            ):
                tick_metadata.pop("usage_limit", None)
                job.payload = {**(job.payload or {}), "metadata": tick_metadata}
                tick_update_fields.append("payload")
            if tick_update_fields:
                tick_update_fields.append("updated_at")
                job.save(update_fields=tick_update_fields)
            return False
        metadata = dict((job.payload or {}).get("metadata") or {})
        metadata["usage_limit"] = refusal
        job.payload = {**(job.payload or {}), "metadata": metadata}
        update_fields = ["payload", "updated_at"]
        if limit_reached and job.limit_reached_at is None:
            job.limit_reached_at = now
            update_fields.append("limit_reached_at")
        should_signal_cancel = False
        if hasattr(job, "cancel_requested_at") and job.cancel_requested_at is None:
            job.cancel_requested_at = now
            update_fields.append("cancel_requested_at")
            should_signal_cancel = True
        if hasattr(job, "cancel_reason") and not job.cancel_reason:
            job.cancel_reason = RUN_CREDIT_LIMIT_CANCEL_REASON
            update_fields.append("cancel_reason")
        job.save(update_fields=update_fields)
        if should_signal_cancel:
            target_job_id = str(job.id)
            transaction.on_commit(
                functools.partial(
                    _cancel_sandbox_workflow_after_credit_cap,
                    target_job_id,
                )
            )
        return True


def record_sandbox_runtime(
    attempt: HostedHarnessAttempt,
    *,
    started: bool = False,
    final: bool = False,
    vcpus: Decimal | float | int | None = None,
    ram_gib: Decimal | float | int | None = None,
    ttl_seconds: int | None = None,
    ended_at: datetime | None = None,
) -> None:
    """Observe active sandbox runtime and queue commit-safe, idempotent V2 sandbox
    compute metering intervals (``sandbox_vcpu_seconds`` and ``sandbox_ram_gib_seconds``)."""
    now = timezone.now()
    attempt_id = attempt.id
    job_id = attempt.job_id
    should_flush = False
    should_check_cap = False

    with transaction.atomic():
        current = (
            HostedHarnessAttempt.no_workspace_objects.select_for_update()
            .select_related("job")
            .get(id=attempt_id)
        )
        observation = dict(current.sandbox_runtime or {})
        if observation.get("ended_at") or (
            not observation.get("started_at") and not started
        ):
            return
        observation.setdefault("started_at", now.isoformat())
        began = parse_datetime(observation["started_at"])
        if began is None:
            began = now
            observation["started_at"] = now.isoformat()

        eff_vcpus, eff_ram = _resolve_attempt_sandbox_resources(
            current, vcpus=vcpus, ram_gib=ram_gib
        )
        observation["billed_vcpus"] = float(eff_vcpus)
        observation["billed_ram_gib"] = float(eff_ram)
        if ttl_seconds is not None and int(ttl_seconds) > 0:
            observation["ttl_seconds"] = int(ttl_seconds)

        if not final:
            observation["last_alive_at"] = now.isoformat()

        effective_end = ended_at or now
        if final:
            candidates = [effective_end]
            stored_ttl = observation.get("ttl_seconds")
            if stored_ttl is not None:
                try:
                    ttl_int = int(stored_ttl)
                    if ttl_int > 0:
                        candidates.append(began + timedelta(seconds=ttl_int))
                except (TypeError, ValueError):
                    pass
            last_alive_raw = observation.get("last_alive_at")
            if last_alive_raw:
                last_alive_dt = parse_datetime(last_alive_raw)
                if last_alive_dt is not None:
                    candidates.append(
                        last_alive_dt
                        + timedelta(seconds=SANDBOX_FINAL_TICK_GRACE_SECONDS)
                    )
            effective_end = min(candidates)

        wall_seconds = max(0.0, (now - began).total_seconds())
        active_seconds = max(0.0, (effective_end - began).total_seconds())
        raw_prev_scheduled = observation.get("scheduled_billed_seconds")
        if raw_prev_scheduled is None:
            raw_prev_scheduled = observation.get("billed_seconds") or 0.0
        prev_scheduled = float(raw_prev_scheduled)

        if final and _is_platform_infra_failure(current):
            billable_total = prev_scheduled
            observation["infra_failure_unbilled"] = True
            observation["pending_billing_intervals"] = []
        else:
            billable_total = max(prev_scheduled, active_seconds)

        delta_seconds = max(0.0, billable_total - prev_scheduled)
        observation["seconds"] = wall_seconds
        observation["billable_seconds"] = billable_total
        observation["observed_at"] = now.isoformat()
        if final:
            observation["ended_at"] = now.isoformat()

        if delta_seconds > 0 and is_cloud_billing_active():
            start_ms = int(round(prev_scheduled * 1000))
            end_ms = int(round(billable_total * 1000))
            if end_ms > start_ms:
                pending = list(observation.get("pending_billing_intervals") or [])
                pending.append(
                    {
                        "start_ms": start_ms,
                        "end_ms": end_ms,
                        "delta_seconds": (end_ms - start_ms) / 1000.0,
                        "vcpus": float(eff_vcpus),
                        "ram_gib": float(eff_ram),
                    }
                )
                observation["pending_billing_intervals"] = pending
                observation["scheduled_billed_seconds"] = end_ms / 1000.0
                should_flush = True
                should_check_cap = not final

        current.sandbox_runtime = observation
        current.save(update_fields=["sandbox_runtime", "updated_at"])

        if should_flush:
            transaction.on_commit(
                lambda: flush_pending_sandbox_runtime_events(attempt_id)
            )

    if should_check_cap:
        _enforce_run_credit_cap_after_sandbox_tick(job_id, now)


_EPOCH_RATE_REDIS: dict[str, Any] = {}


@dataclass(frozen=True)
class EpochOrgLimits:
    """Effective per-organization Epoch quotas and start rate limit."""

    max_running: int
    max_queued: int
    monthly_runs: int
    monthly_spend_credits: int
    start_rate_per_hour: int


@dataclass(frozen=True)
class EpochRateLimitDecision:
    """Outcome of checking or consuming the hourly Epoch start rate limit."""

    allowed: bool
    limit: int
    current: int = 0
    retry_after: int = 0
    reason: str = ""


def _epoch_default_limits() -> EpochOrgLimits:
    return EpochOrgLimits(
        max_running=int(settings.AGENT_FIX_MAX_RUNNING_PER_ORG),
        max_queued=int(settings.AGENT_FIX_MAX_QUEUED_PER_ORG),
        monthly_runs=int(settings.AGENT_FIX_MONTHLY_RUNS_PER_ORG),
        monthly_spend_credits=int(settings.AGENT_FIX_MONTHLY_SPEND_CREDITS_PER_ORG),
        start_rate_per_hour=int(settings.AGENT_FIX_START_RATE_PER_HOUR),
    )


# Epoch monthly spend cap, in $1.00 credits under both keys (ee's billing.yaml
# states the same dollar caps in each: free 15, -1 unlimited). The newer key wins
# when both hold a value at the same level.
EPOCH_MONTHLY_SPEND_KEYS = ("epoch_monthly_spend_usd", "epoch_monthly_spend_credits")


def _epoch_monthly_spend_org_override(org_id: str) -> int | None:
    """The org's own monthly spend cap row on either key, or None.

    Read from the table rather than ``Entitlements.get_entitlement`` because its
    answer (and cache) does not say whether a value is the org's own or the
    plan default, and an org's own cap must beat any plan default. An explicit
    row beats a grandfathered one; at the same level the newer key wins.
    """
    from ee.usage.models.usage import PlanEntitlement
    from ee.usage.services.entitlements import GRANDFATHERED_PLAN

    try:
        UUID(str(org_id))
    except ValueError:
        return None  # not an organization id, so it has no rows
    found: dict[tuple[bool, str], int] = {}
    for feature, plan, value in PlanEntitlement.objects.filter(
        feature__in=EPOCH_MONTHLY_SPEND_KEYS,
        organization_id=org_id,
        deleted=False,
        value_int__isnull=False,
    ).values_list("feature", "plan", "value_int"):
        if value is not None:
            found.setdefault((plan == GRANDFATHERED_PLAN, feature), value)
    for grandfathered in (False, True):
        for feature in EPOCH_MONTHLY_SPEND_KEYS:
            if (grandfathered, feature) in found:
                return found[(grandfathered, feature)]
    return None


def _epoch_monthly_spend_usd(
    org_id: str, entitlement_int: Callable[[str], int | None], fallback: int
) -> int:
    """Org override on either key, then the plan default, newer key first."""
    override = _epoch_monthly_spend_org_override(org_id)
    if override is not None:
        return override
    for feature in EPOCH_MONTHLY_SPEND_KEYS:
        value = entitlement_int(feature)
        if value is not None:
            return value
    return fallback


def epoch_org_limits(organization_id: Any) -> EpochOrgLimits:
    """Resolve per-org Epoch quotas from Cloud entitlements with settings fallbacks.

    Uses ``Entitlements.get_entitlement()`` instead of ``get_limit()`` so missing keys
    fall back to ``settings.AGENT_FIX_*`` instead of coercing ``None`` to ``0``.
    """
    defaults = _epoch_default_limits()
    if not is_cloud_billing_active():
        return defaults
    from ee.usage.services.entitlements import Entitlements

    org_id = str(organization_id)

    def _entitlement_int(feature: str) -> int | None:
        val = Entitlements.get_entitlement(org_id, feature)
        if isinstance(val, int) and not isinstance(val, bool):
            return val
        return None

    def _resolve(feature: str, fallback: int) -> int:
        val = _entitlement_int(feature)
        return fallback if val is None else val

    return EpochOrgLimits(
        max_running=_resolve("epoch_max_running", defaults.max_running),
        max_queued=_resolve("epoch_max_queued", defaults.max_queued),
        monthly_runs=_resolve("epoch_monthly_runs", defaults.monthly_runs),
        monthly_spend_credits=_epoch_monthly_spend_usd(
            org_id, _entitlement_int, defaults.monthly_spend_credits
        ),
        start_rate_per_hour=_resolve(
            "epoch_start_rate_per_hour", defaults.start_rate_per_hour
        ),
    )


def _resolve_epoch_max_running(organization_id: Any) -> int:
    """Resolve only the per-org ``epoch_max_running`` quota (single entitlement lookup)."""
    fallback = int(settings.AGENT_FIX_MAX_RUNNING_PER_ORG)
    if not is_cloud_billing_active():
        return fallback
    from ee.usage.services.entitlements import Entitlements

    val = Entitlements.get_entitlement(str(organization_id), "epoch_max_running")
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    return fallback


def effective_org_max_running(organization_id: Any) -> int:
    """Effective per-org concurrent running cap, clamped to the global platform ceiling."""
    platform_cap = max(0, int(settings.AGENT_FIX_MAX_RUNNING))
    limit = _resolve_epoch_max_running(organization_id)
    if limit < 0:
        return platform_cap
    return min(limit, platform_cap)


def _epoch_rate_redis(redis_url: str) -> Any:
    from tfc.utils.request_redis import RequestRedis

    client = _EPOCH_RATE_REDIS.get(redis_url)
    if client is None:
        client = RequestRedis.at(redis_url)
        _EPOCH_RATE_REDIS[redis_url] = client
    return client


def check_epoch_start_rate(
    organization_id: Any, *, consume: bool = True
) -> EpochRateLimitDecision:
    """Check or consume one slot in the organization's hourly Epoch start rate limit."""
    org_id = str(organization_id)
    fallback = int(settings.AGENT_FIX_START_RATE_PER_HOUR)
    if is_cloud_billing_active():
        from ee.usage.services.rate_limiter import RateLimiter

        res = RateLimiter.check(
            org_id, "epoch_start", consume=consume, fallback_limit=fallback
        )
        return EpochRateLimitDecision(
            allowed=res.allowed,
            limit=res.limit,
            current=res.current,
            retry_after=res.retry_after,
            reason=res.reason,
        )

    if fallback == -1:
        return EpochRateLimitDecision(allowed=True, limit=-1)

    now = datetime.now(UTC)
    retry_after = max(1, 3600 - (now.minute * 60 + now.second))
    if fallback == 0:
        return EpochRateLimitDecision(
            allowed=False,
            limit=0,
            current=0,
            retry_after=retry_after,
            reason="Rate limit exceeded: 0 epoch_start requests per hour",
        )

    redis_url = getattr(settings, "REDIS_URL", "redis://localhost:6379/0")
    window_key = f"rl:{org_id}:epoch_start:{now.strftime('%Y%m%d%H')}"
    try:
        client = _epoch_rate_redis(redis_url)
        if consume:
            current = int(client.incr(window_key))
            if current == 1:
                client.expire(window_key, 7200)
            over_limit = current > fallback
        else:
            raw_current = client.get(window_key)
            current = int(raw_current) if raw_current is not None else 0
            over_limit = current >= fallback
        if over_limit:
            return EpochRateLimitDecision(
                allowed=False,
                limit=fallback,
                current=current,
                retry_after=retry_after,
                reason=f"Rate limit exceeded: {fallback} epoch_start requests per hour",
            )
        return EpochRateLimitDecision(
            allowed=True,
            limit=fallback,
            current=current,
            retry_after=retry_after,
        )
    except Exception:
        logger.warning(
            "epoch_start_rate_check_failed",
            exc_info=True,
            extra={"organization_id": org_id},
        )
        return EpochRateLimitDecision(allowed=True, limit=fallback)
