"""The one place the ask engine reaches into ``ee``.

Open code (``simulate.services.ask_engine``, ``simulate.services.ask_selection``)
imports from HERE, never from ``ee.*``. Each function gives the open build's
answer when the ``ee`` code it needs is absent, and says what that answer is.
The question asked here is whether the code is present (the evaluator, the
decision model's client, billing), not whether this install is licensed. What
may be asked is decided by the graders' own rules, asked through this module at
the check and again at the launch (``ask_selection.launch_gate``).

``_ee`` is the only import of ``ee`` in this module; every function goes
through it.
"""

from __future__ import annotations

import importlib
import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from types import ModuleType
from typing import Any
from uuid import UUID

logger = logging.getLogger(__name__)

CREDIT_USD = Decimal("0.01")


@dataclass(frozen=True)
class RunUsageLedgerEntry:
    """One succeeded billing ledger row attributed to a simulation run."""

    row_id: int
    event_id: str
    event_type: str
    dimension: str
    period: str
    amount_raw: Decimal
    amount_display: Decimal
    timestamp: datetime
    cost_estimate_usd: Decimal | None
    properties: Mapping[str, Any]


@dataclass(frozen=True)
class PricingTierBand:
    """One graduated pricing band in display units."""

    tier_start: Decimal
    tier_end: Decimal | None
    price_per_unit_usd: Decimal


@dataclass(frozen=True)
class DimensionPricingSchedule:
    """Authoritative pricing tiers and free allowance for one org + billing dimension."""

    dimension: str
    tiers: tuple[PricingTierBand, ...]
    native_to_display_divisor: Decimal = Decimal("1")
    free_allowance_display: Decimal = Decimal("0")
    unlimited_free: bool = False
    has_org_override: bool = False
    pricing_configured: bool = False


@dataclass(frozen=True)
class PeriodUsageWindow:
    """Earliest and latest event bounds of one run within a (period, dimension)."""

    min_ts: datetime
    min_row_id: int | None
    max_ts: datetime
    max_row_id: int | None


@dataclass(frozen=True)
class InterleavedUsageEvent:
    """One other-run org usage event occurring between a run's earliest and latest events."""

    timestamp: datetime
    row_id: int
    amount_display: Decimal


def _ee(module: str) -> ModuleType | None:
    """``module`` imported, or None where the ``ee`` code is absent. Only the module
    itself (or one of its parents) being missing counts as absent: a dependency that
    a present module imports and cannot find is a packaging fault and is raised."""
    try:
        return importlib.import_module(module)
    except ModuleNotFoundError as exc:
        if not exc.name or not (
            module == exc.name or module.startswith(f"{exc.name}.")
        ):
            raise
        return None


# --- billing ------------------------------------------------------------------------


def eval_usage_check(organization_id: Any, api_call_type: str) -> Any:
    """Billing's usage check for an evaluator's call type, or None where billing is
    absent. Errors from billing itself are the caller's to handle."""
    metering = _ee("ee.usage.services.metering")
    if metering is None:
        return None
    return metering.check_usage(str(organization_id), api_call_type)


def resolve_jev_route(
    model: str, organization_id: Any, workspace_id: Any = None
) -> Any:
    """Resolve a native Jev model to BYOK or gateway-managed route.

    Where ``ee.jev.routing`` is absent (OSS), falls back to the BYOK TypeSafe
    key check.
    """
    from types import SimpleNamespace

    routing = _ee("ee.jev.routing")
    if routing is not None:
        return routing.resolve_jev_route(model, organization_id, workspace_id)
    from evaluations.engine import instance

    api_key = instance._get_typesafe_api_key(
        str(organization_id), None if workspace_id is None else str(workspace_id)
    )
    return SimpleNamespace(
        mode="byok",
        payer="own_provider_key",
        api_key=api_key,
        managed_route=None,
        is_managed=False,
        is_byok=True,
    )


def check_managed_jev_wallet(organization_id: Any) -> Any:
    """Cloud preflight wallet check for managed Jev runs, or None off Cloud/OSS."""
    routing = _ee("ee.jev.routing")
    if routing is None:
        return None
    return routing.check_managed_jev_wallet(organization_id)


def is_usage_limit(denied: Exception) -> bool:
    """Whether an evaluation was denied because the organisation ran out of usage.
    False where billing is absent: nothing is metered there."""
    exceptions = _ee("ee.usage.exceptions")
    if exceptions is None:
        return False
    return isinstance(denied, exceptions.UsageLimitExceeded)


def predates_pricing_v2(organization_id: Any) -> bool:
    """Whether the organization existed before Pricing V2, on any plan. True where
    that pricing is absent: nothing changed there for anyone. True as well when the
    database cannot tell, so an outage takes nothing away from an organization."""
    from django.db import Error as DatabaseError

    entitlements = _ee("ee.cloud.billing.entitlements_v2")
    predates = getattr(entitlements, "org_predates_pricing_v2", None)
    if predates is None:
        return True
    try:
        return bool(predates(str(organization_id)))
    except DatabaseError:
        logger.warning(
            "pricing_v2_age_lookup_failed organization_id=%s",
            organization_id,
            exc_info=True,
        )
        return True


# --- the agent evaluator ----------------------------------------------------------------


def agent_evaluator_present() -> bool:
    """Whether a configured eval can be graded in this build. Grading takes
    ``AgentEvaluator`` from the evaluators' package
    (``agentic_eval.core_evals.fi_evals``), which falls back to a stub on any
    import error of that module or of the one beside it: this reads the same name,
    so the two cannot disagree, and it never raises."""
    from agentic_eval.core_evals import fi_evals

    return isinstance(fi_evals.AgentEvaluator, type)


def agent_judge_is_v2(organization_id: Any) -> bool:
    """Whether this organization's agent evals run on a v2 engine. False where the
    evaluator is absent."""
    if _ee("ee.agent_runtime.selection") is None:
        return False
    from model_hub.services.agent_engine_groups import engine_for_eval

    return bool(engine_for_eval(organization_id).v2)


def agent_message_too_large(
    criteria: str,
    values: Mapping[str, str],
    template_format: str,
    *,
    organization_id: Any = None,
    model: str | None = None,
    agent_mode: str | None = None,
) -> bool:
    """Whether the agent evaluator would not grade this message as it is: a value
    over its context limit is windowed, and rendered criteria the evaluator's
    first-message fit refuses are never sent. Rendered and fitted with the
    evaluator's own functions, so this check and the grading cannot disagree.
    An ask carries no examples, so none are passed. False where the evaluator
    is absent: agent evals don't run there.

    On a v2 engine a long value keeps its place or moves behind a handle, so only
    what the evaluator itself would refuse is too large. That depends on the
    organization, the model's window and whether the mode has tools."""
    first_message = _ee("ee.evals.llm.agent_evaluator.context.first_message")
    evaluator = _ee("ee.evals.llm.agent_evaluator.evaluator")
    if first_message is None or evaluator is None:
        return False
    if organization_id is not None and agent_judge_is_v2(organization_id):
        judge = evaluator.AgentEvaluator(
            rule_prompt=criteria,
            template_format=template_format,
            model=model,
            agent_mode=agent_mode or "agent",
            organization_id=str(organization_id),
        )
        judge.read_inputs_as_text = True
        return bool(judge.refuses_as_too_large(dict(values)))
    if any(len(value) > evaluator._MAX_CONTEXT_CHARS for value in values.values()):
        return True
    renderer = evaluator.AgentEvaluator(
        rule_prompt=criteria, template_format=template_format
    )
    rendered = renderer._render_prompt(list(values), dict(values), [])
    return bool(first_message.fit_first_message(prompt=rendered).refused)


def agent_run_deadline_seconds() -> float | None:
    """The agent evaluator's own wall-clock deadline for one run, read from it, or
    None where the evaluator is absent (nothing configured runs there)."""
    evaluator = _ee("ee.evals.llm.agent_evaluator.evaluator")
    if evaluator is None:
        return None
    return float(evaluator.AGENT_RUN_TIMEOUT_SECONDS)


def agent_criteria_read_context(criteria: str, data_injection: Any) -> bool:
    """Whether the agent evaluator would fill part of these criteria from context its
    caller passes: a {{call.x}}, {{row}}, {{span.x}}, {{trace.x}} or {{session.x}}
    reference, or a data-injection flag that asks for one. True where the evaluator
    is absent, so nothing is offered on a guess."""
    from common.utils.data_injection import normalize

    evaluator = _ee("ee.evals.llm.agent_evaluator.evaluator")
    if evaluator is None:
        return True
    if evaluator._detect_auto_context_roots(criteria or ""):
        return True
    flags = normalize(data_injection)
    return any(on for flag, on in flags.items() if flag != "variables_only")


# --- the graders' own rules ---------------------------------------------------------


def decision_model_refusal(model: str, organization_id: Any) -> tuple[str, str] | None:
    """Why the engine would refuse to grade with this decision model, as a code and
    a message, or None. It asks what the engine asks at grading
    (``evaluations.engine.instance``): the build must hold Jev's code, then, for a
    model billed as Jev, the organisation must be allowed Jev models. Both are
    answered by those rules as they stand, not decided here. Not a decision model:
    None (the caller refuses an unknown model itself)."""
    from evaluations.decision_models import is_decision_model, uses_jev_billing
    from evaluations.engine import instance
    from tfc.capabilities import service as capability_service
    from tfc.capabilities.errors import CapabilityDenied

    if not is_decision_model(model):
        return None
    try:
        instance.reject_jev_without_code()
    except CapabilityDenied as denied:
        return "JEV_UNAVAILABLE", str(denied.detail)
    if uses_jev_billing(model):
        try:
            capability_service.check_or_raise("jev_models", org_id=str(organization_id))
        except CapabilityDenied as denied:
            return "JEV_MODELS_DENIED", str(denied.detail)
    return None


# --- the decision model -----------------------------------------------------------------


def decision_input_too_large(
    model: str, template: Any, values: Mapping[str, str]
) -> bool:
    """Whether the decision model would refuse this input as too large, built with
    the decision model's own mapping, renderer and limits, so nothing here copies a
    number. False where the decision model's code is absent: it is not called there."""
    from evaluations.decision_models import get_decision_model, is_decision_model
    from tfc.ee_gates import is_jev_model

    rendering = _ee("ee.evals.llm.custom_prompt_evaluator.rendering")
    mapping_module = _ee("ee.jev.mapping")
    if rendering is None or mapping_module is None:
        return False
    if not is_decision_model(model):
        return False
    from jinja2 import StrictUndefined
    from jinja2.sandbox import SandboxedEnvironment

    config = {**(template.config or {}), "model": model}
    mapping = mapping_module.validate_jev_mapping(
        None,
        output=config.get("output"),
        choice_scores=template.choice_scores,
        multi_choice=False,
        config=config,
    )
    environment = SandboxedEnvironment(undefined=StrictUndefined)
    rendered = [
        rendering.render_prompt(
            config["rule_prompt"],
            dict(values),
            config.get("template_format", "mustache"),
            environment,
        )[0],
        "The state contains the input variables: " + ", ".join(values) + ".",
    ]
    question_id, question = mapping_module.build_question(mapping, rendered)
    state = mapping_module.build_state(dict(values))
    try:
        mapping_module.check_input_size(
            {"model": model, "state": state, "questions": {question_id: question}}
        )
    except mapping_module.JevMappingError:
        return True
    spec = get_decision_model(model)
    if spec is not None and not is_jev_model(model):
        state_text = (
            state
            if isinstance(state, str)
            else json.dumps(state, ensure_ascii=False, allow_nan=False)
        )
        return len(state_text.encode("utf-8")) > spec.max_state_bytes
    return False


# --- run cost & usage ledger ------------------------------------------------------------


def has_usage_billing() -> bool:
    """Whether ``ee.usage`` billing models or config are present in this build."""
    return (
        _ee("ee.usage.models.usage") is not None
        or _ee("ee.usage.services.config") is not None
    )


def price_usage_usd(
    schedule: DimensionPricingSchedule,
    *,
    prior_usage_display: Decimal,
    quantity_display: Decimal,
) -> Decimal:
    """Charge in USD for ``quantity_display`` starting after ``prior_usage_display``."""
    zero = Decimal("0")
    if quantity_display <= zero or schedule.unlimited_free or not schedule.tiers:
        return zero
    interval_start = max(zero, prior_usage_display)
    interval_end = interval_start + quantity_display
    free_floor = max(zero, schedule.free_allowance_display)
    total_usd = zero
    for tier in schedule.tiers:
        band_start = max(interval_start, tier.tier_start)
        if tier.price_per_unit_usd > zero and free_floor > band_start:
            band_start = free_floor
        band_end = (
            interval_end if tier.tier_end is None else min(interval_end, tier.tier_end)
        )
        if band_end > band_start:
            total_usd += (band_end - band_start) * tier.price_per_unit_usd
    return total_usd


def usage_ledger_entries_for_run(
    organization_id: Any,
    *,
    test_execution_id: Any,
    harness_job_id: Any | None = None,
    call_execution_ids: Sequence[Any] = (),
    since: datetime | None = None,
) -> list[RunUsageLedgerEntry]:
    """Succeeded billing ledger rows for one simulation run, or [] where billing is absent."""
    usage_models = _ee("ee.usage.models.usage")
    if usage_models is None:
        return []

    from django.db.models import Q

    execution_id_text = str(test_execution_id)
    run_filter = Q(properties__test_execution_id=execution_id_text) | Q(
        properties__source_id=execution_id_text
    )
    if harness_job_id is not None:
        job_id_text = str(harness_job_id)
        run_filter |= Q(properties__harness_job_id=job_id_text) | Q(
            properties__source_id=job_id_text
        )
    if call_execution_ids:
        call_id_texts = [str(call_id) for call_id in call_execution_ids if call_id]
        if call_id_texts:
            run_filter |= Q(properties__call_execution_id__in=call_id_texts) | Q(
                properties__source_id__in=call_id_texts
            )

    base_filters: dict[str, Any] = {
        "organization_id": organization_id,
        "status": "success",
    }
    if since is not None:
        base_filters["timestamp__gte"] = since

    rows = (
        usage_models.UsageEventLog.objects.filter(
            run_filter,
            **base_filters,
        )
        .order_by("timestamp", "id")
        .values(
            "id",
            "event_id",
            "event_type",
            "dimension",
            "period",
            "amount_raw",
            "amount_display",
            "timestamp",
            "cost_estimate",
            "properties",
        )
    )
    return [
        RunUsageLedgerEntry(
            row_id=int(row["id"]),
            event_id=str(row["event_id"]),
            event_type=str(row["event_type"]),
            dimension=str(row["dimension"]),
            period=str(row["period"]),
            amount_raw=Decimal(str(row["amount_raw"])),
            amount_display=Decimal(str(row["amount_display"])),
            timestamp=row["timestamp"],
            cost_estimate_usd=(
                Decimal(str(row["cost_estimate"]))
                if row["cost_estimate"] is not None
                else None
            ),
            properties=(
                dict(row["properties"])
                if isinstance(row["properties"], Mapping)
                else {}
            ),
        )
        for row in rows
    ]


def _config_tiers_to_bands(tiers: Sequence[Any]) -> tuple[PricingTierBand, ...]:
    bands: list[PricingTierBand] = []
    tier_start = Decimal("0")
    for tier in tiers:
        tier_end = (
            Decimal(str(tier.up_to))
            if getattr(tier, "up_to", None) is not None
            else None
        )
        bands.append(
            PricingTierBand(
                tier_start=tier_start,
                tier_end=tier_end,
                price_per_unit_usd=Decimal(str(tier.price_per_unit)),
            )
        )
        if tier_end is not None:
            tier_start = tier_end
    return tuple(bands)


def billing_dimension_pricing_schedules(
    organization_id: Any, dimensions: Sequence[str]
) -> dict[str, DimensionPricingSchedule]:
    """Authoritative tiered pricing schedules per dimension, preserving free tiers and zero-price org overrides."""
    requested = list(dict.fromkeys(dimensions))
    if not requested:
        return {}

    usage_models = _ee("ee.usage.models.usage")
    config_module = _ee("ee.usage.services.config")
    if usage_models is None and config_module is None:
        return {
            dimension: DimensionPricingSchedule(
                dimension=dimension,
                tiers=(),
                native_to_display_divisor=Decimal("1"),
                pricing_configured=False,
            )
            for dimension in requested
        }

    billing_config = None
    if config_module is not None:
        try:
            billing_config = config_module.BillingConfig.get()
        except config_module.BillingConfigError:
            logger.warning(
                "billing_config_unavailable_for_run_cost dimensions=%s",
                requested,
                exc_info=True,
            )

    org_tiers: dict[str, list[PricingTierBand]] = {}
    default_tiers: dict[str, list[PricingTierBand]] = {}
    display_units: dict[str, str] = {}
    if usage_models is not None:
        from django.db.models import Q

        pricing_rows = (
            usage_models.PlanPricing.no_workspace_objects.filter(
                Q(organization_id=organization_id) | Q(organization__isnull=True),
                dimension__in=requested,
                deleted=False,
            )
            .order_by("tier_start", "id")
            .values_list(
                "dimension",
                "organization_id",
                "tier_start",
                "tier_end",
                "price_per_unit",
                "display_unit",
            )
        )
        for (
            dimension,
            tier_org_id,
            tier_start,
            tier_end,
            price_per_unit,
            display_unit,
        ) in pricing_rows:
            band = PricingTierBand(
                tier_start=Decimal(str(tier_start)),
                tier_end=Decimal(str(tier_end)) if tier_end is not None else None,
                price_per_unit_usd=Decimal(str(price_per_unit)),
            )
            target = org_tiers if tier_org_id is not None else default_tiers
            target.setdefault(dimension, []).append(band)
            if display_unit and dimension not in display_units:
                display_units[dimension] = str(display_unit)

    divisors: dict[str, Decimal] = {}
    for dimension in requested:
        divisor = Decimal("1")
        if billing_config is not None:
            try:
                dim_cfg = billing_config.get_dimension(dimension)
                divisor = Decimal(str(dim_cfg.native_to_display_divisor))
                if dim_cfg.display_unit and dimension not in display_units:
                    display_units[dimension] = str(dim_cfg.display_unit)
            except KeyError:
                divisor = Decimal("1")
        divisors[dimension] = divisor if divisor > 0 else Decimal("1")

    org_plan = "free"
    org_entitlements: dict[str, int] = {}
    plan_entitlements: dict[str, int] = {}
    if usage_models is not None:
        from django.db.models import Q

        sub_plan = (
            usage_models.OrganizationSubscription.no_workspace_objects.filter(
                organization_id=organization_id,
                deleted=False,
            )
            .values_list("plan", flat=True)
            .first()
        )
        if sub_plan:
            org_plan = str(sub_plan)

        feature_keys: list[str] = []
        for dimension in requested:
            feature_keys.append(f"free_{dimension}")
            unit_label = display_units.get(dimension)
            if unit_label:
                feature_keys.append(f"free_{dimension}_{unit_label.lower()}")
        unique_features = list(dict.fromkeys(feature_keys))
        if unique_features:
            ent_rows = usage_models.PlanEntitlement.no_workspace_objects.filter(
                Q(organization_id=organization_id)
                | Q(organization__isnull=True, plan=org_plan),
                feature__in=unique_features,
                deleted=False,
                value_int__isnull=False,
            ).values_list("feature", "organization_id", "value_int")
            for feature, ent_org_id, value_int in ent_rows:
                if ent_org_id is not None:
                    org_entitlements[str(feature)] = int(value_int)
                else:
                    plan_entitlements[str(feature)] = int(value_int)

    schedules: dict[str, DimensionPricingSchedule] = {}
    for dimension in requested:
        has_org_override = dimension in org_tiers
        if has_org_override:
            tiers = tuple(org_tiers[dimension])
            pricing_configured = True
        elif dimension in default_tiers:
            tiers = tuple(default_tiers[dimension])
            pricing_configured = True
        elif billing_config is not None and billing_config.get_pricing_tiers(dimension):
            tiers = _config_tiers_to_bands(billing_config.get_pricing_tiers(dimension))
            pricing_configured = True
        elif dimension == "ai_credits":
            tiers = (
                PricingTierBand(
                    tier_start=Decimal("0"),
                    tier_end=None,
                    price_per_unit_usd=CREDIT_USD,
                ),
            )
            pricing_configured = True
        else:
            tiers = ()
            pricing_configured = False

        candidate_keys = []
        unit_label = display_units.get(dimension)
        if unit_label:
            candidate_keys.append(f"free_{dimension}_{unit_label.lower()}")
        candidate_keys.append(f"free_{dimension}")

        free_value_int: int | None = None
        for key in candidate_keys:
            if key in org_entitlements:
                free_value_int = org_entitlements[key]
                break
        if free_value_int is None and not has_org_override:
            for key in candidate_keys:
                if key in plan_entitlements:
                    free_value_int = plan_entitlements[key]
                    break

        unlimited_free = False
        free_allowance = Decimal("0")
        if free_value_int is not None:
            if free_value_int < 0:
                unlimited_free = True
            else:
                free_allowance = Decimal(free_value_int)
        elif not has_org_override and billing_config is not None:
            cfg_free = billing_config.get_free_allowance(dimension, org_plan)
            if cfg_free < 0:
                unlimited_free = True
            elif cfg_free > 0:
                free_allowance = Decimal(str(cfg_free))

        schedules[dimension] = DimensionPricingSchedule(
            dimension=dimension,
            tiers=tiers,
            native_to_display_divisor=divisors[dimension],
            free_allowance_display=free_allowance,
            unlimited_free=unlimited_free,
            has_org_override=has_org_override,
            pricing_configured=pricing_configured,
        )

    return schedules


def period_usage_context_by_dimension(
    organization_id: Any,
    *,
    period_windows: Mapping[tuple[str, str], PeriodUsageWindow],
    exclude_event_ids: Sequence[str] = (),
) -> tuple[
    dict[tuple[str, str], Decimal], dict[tuple[str, str], list[InterleavedUsageEvent]]
]:
    """Return prior org usage before each run window plus sorted interleaved other-run events within it."""
    zero = Decimal("0")
    if not period_windows:
        return {}, {}

    usage_models = _ee("ee.usage.models.usage")
    if usage_models is None:
        return (
            dict.fromkeys(period_windows, zero),
            {key: [] for key in period_windows},
        )

    from django.db.models import Q, Sum

    periods = sorted({period for period, _ in period_windows})
    dimensions = sorted({dimension for _, dimension in period_windows})

    excluded_uuids: list[UUID] = []
    for raw_id in exclude_event_ids:
        try:
            excluded_uuids.append(UUID(str(raw_id)))
        except (TypeError, ValueError):
            continue

    prior_q = Q()
    interleaved_q = Q()
    has_interleaved_window = False
    for (period, dimension), window in period_windows.items():
        if window.min_row_id is not None:
            prior_pair = Q(period=period, dimension=dimension) & (
                Q(timestamp__lt=window.min_ts)
                | Q(timestamp=window.min_ts, id__lt=window.min_row_id)
            )
            after_min = Q(timestamp__gt=window.min_ts) | Q(
                timestamp=window.min_ts, id__gt=window.min_row_id
            )
        else:
            prior_pair = Q(
                period=period,
                dimension=dimension,
                timestamp__lte=window.min_ts,
            )
            after_min = Q(timestamp__gt=window.min_ts)
        prior_q |= prior_pair

        window_spans = window.max_ts > window.min_ts or (
            window.max_ts == window.min_ts
            and window.min_row_id is not None
            and (window.max_row_id is None or window.max_row_id > window.min_row_id)
        )
        if window_spans:
            if window.max_row_id is not None:
                before_max = Q(timestamp__lt=window.max_ts) | Q(
                    timestamp=window.max_ts, id__lt=window.max_row_id
                )
            else:
                before_max = Q(timestamp__lte=window.max_ts)
            interleaved_q |= (
                Q(period=period, dimension=dimension) & after_min & before_max
            )
            has_interleaved_window = True

    prior_filter = prior_q
    if excluded_uuids:
        prior_filter = prior_filter & ~Q(event_id__in=excluded_uuids)

    log_rows = (
        usage_models.UsageEventLog.objects.filter(
            organization_id=organization_id,
            period__in=periods,
            dimension__in=dimensions,
            status="success",
        )
        .values("period", "dimension")
        .annotate(
            total_logged=Sum("amount_display"),
            prior_logged=Sum("amount_display", filter=prior_filter),
        )
    )
    total_logged_map: dict[tuple[str, str], Decimal] = {}
    prior_logged_map: dict[tuple[str, str], Decimal] = {}
    for row in log_rows:
        key = (str(row["period"]), str(row["dimension"]))
        total_logged_map[key] = (
            Decimal(str(row["total_logged"]))
            if row["total_logged"] is not None
            else zero
        )
        prior_logged_map[key] = (
            Decimal(str(row["prior_logged"]))
            if row["prior_logged"] is not None
            else zero
        )

    summary_rows = usage_models.UsageSummary.no_workspace_objects.filter(
        organization_id=organization_id,
        period__in=periods,
        dimension__in=dimensions,
        deleted=False,
    ).values_list("period", "dimension", "total_usage")
    summary_map: dict[tuple[str, str], Decimal] = {
        (str(period), str(dimension)): Decimal(str(total_usage))
        for period, dimension, total_usage in summary_rows
    }

    prior_result: dict[tuple[str, str], Decimal] = {}
    for key in period_windows:
        total_logged = total_logged_map.get(key, zero)
        prior_logged = prior_logged_map.get(key, zero)
        summary_total = summary_map.get(key, zero)
        unlogged_prior = max(zero, summary_total - total_logged)
        prior_result[key] = prior_logged + unlogged_prior

    interleaved_result: dict[tuple[str, str], list[InterleavedUsageEvent]] = {
        key: [] for key in period_windows
    }
    if has_interleaved_window:
        interleaved_qs = usage_models.UsageEventLog.objects.filter(
            interleaved_q,
            organization_id=organization_id,
            status="success",
        )
        if excluded_uuids:
            interleaved_qs = interleaved_qs.exclude(event_id__in=excluded_uuids)
        for period, dimension, ts, row_id, amount_display in interleaved_qs.order_by(
            "timestamp", "id"
        ).values_list("period", "dimension", "timestamp", "id", "amount_display"):
            key = (str(period), str(dimension))
            if key in interleaved_result:
                interleaved_result[key].append(
                    InterleavedUsageEvent(
                        timestamp=ts,
                        row_id=int(row_id),
                        amount_display=max(zero, Decimal(str(amount_display))),
                    )
                )

    return prior_result, interleaved_result


def price_authoring_stage_credits(stage: Mapping[str, Any]) -> Decimal | None:
    """Price one unsealed authoring stage in AI credits, or None when billing is absent or unpriced."""
    config_module = _ee("ee.usage.services.config")
    if config_module is None:
        return None

    from simulate.services.harness_usage import _authoring_stage_record
    from simulate.services.hosted_harness import HostedHarnessError

    try:
        record = _authoring_stage_record(dict(stage))
    except (HostedHarnessError, config_module.BillingConfigError):
        logger.warning("authoring_stage_pricing_unavailable", exc_info=True)
        return None
    if record is None:
        return None
    return Decimal(str(record["credits"]))
