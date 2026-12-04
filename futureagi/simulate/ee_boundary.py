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

logger = logging.getLogger(__name__)

CREDIT_USD = Decimal("0.01")


@dataclass(frozen=True)
class RunUsageLedgerEntry:
    """One succeeded billing ledger row attributed to a simulation run."""

    event_id: str
    event_type: str
    dimension: str
    amount_raw: Decimal
    amount_display: Decimal
    timestamp: datetime
    cost_estimate_usd: Decimal | None
    properties: Mapping[str, Any]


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


def is_usage_limit(denied: Exception) -> bool:
    """Whether an evaluation was denied because the organisation ran out of usage.
    False where billing is absent: nothing is metered there."""
    exceptions = _ee("ee.usage.exceptions")
    if exceptions is None:
        return False
    return isinstance(denied, exceptions.UsageLimitExceeded)


# --- the agent evaluator ----------------------------------------------------------------


def agent_message_too_large(
    criteria: str, values: Mapping[str, str], template_format: str
) -> bool:
    """Whether the agent evaluator would cut this message: a value over its context
    limit is windowed, and the rendered criteria, sent as one message, are cut head
    and tail over the per-message cap. Rendered with the evaluator's own function and
    limits. False where the evaluator is absent: agent evals don't run there."""
    budget = _ee("ee.evals.llm.agent_evaluator.context.budget")
    evaluator = _ee("ee.evals.llm.agent_evaluator.evaluator")
    if budget is None or evaluator is None:
        return False
    if any(len(value) > evaluator._MAX_CONTEXT_CHARS for value in values.values()):
        return True
    renderer = evaluator.AgentEvaluator(
        rule_prompt=criteria, template_format=template_format
    )
    rendered = renderer._render_prompt(list(values), dict(values), [])
    cap: int = budget.PER_MESSAGE_CHARS_CAP
    return len(rendered) > cap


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


def usage_ledger_entries_for_run(
    organization_id: Any,
    *,
    test_execution_id: Any,
    harness_job_id: Any | None = None,
    call_execution_ids: Sequence[Any] = (),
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
        call_id_texts = [str(call_id) for call_id in call_execution_ids]
        run_filter |= Q(properties__source_id__in=call_id_texts)

    rows = (
        usage_models.UsageEventLog.objects.filter(
            run_filter,
            organization_id=organization_id,
            status="success",
        )
        .order_by("timestamp", "id")
        .values(
            "event_id",
            "event_type",
            "dimension",
            "amount_raw",
            "amount_display",
            "timestamp",
            "cost_estimate",
            "properties",
        )
    )
    return [
        RunUsageLedgerEntry(
            event_id=str(row["event_id"]),
            event_type=str(row["event_type"]),
            dimension=str(row["dimension"]),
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


def billing_dimension_credit_rates(
    organization_id: Any, dimensions: Sequence[str]
) -> dict[str, Decimal]:
    """Credits charged per native unit for each billing dimension, or 0 where billing is absent."""
    requested = list(dict.fromkeys(dimensions))
    rates: dict[str, Decimal] = {
        dimension: (Decimal("1") if dimension == "ai_credits" else Decimal("0"))
        for dimension in requested
    }
    lookup_dimensions = [
        dimension for dimension in requested if dimension != "ai_credits"
    ]
    if not lookup_dimensions:
        return rates

    usage_models = _ee("ee.usage.models.usage")
    config_module = _ee("ee.usage.services.config")
    if usage_models is None and config_module is None:
        return rates

    paid_usd_by_dimension: dict[str, Decimal] = {}
    if usage_models is not None:
        from django.db.models import Q

        pricing_rows = (
            usage_models.PlanPricing.no_workspace_objects.filter(
                Q(organization_id=organization_id) | Q(organization__isnull=True),
                dimension__in=lookup_dimensions,
                price_per_unit__gt=0,
            )
            .order_by("tier_start")
            .values_list("dimension", "organization_id", "price_per_unit")
        )
        org_prices: dict[str, Decimal] = {}
        default_prices: dict[str, Decimal] = {}
        for dimension, tier_org_id, price_per_unit in pricing_rows:
            target = org_prices if tier_org_id is not None else default_prices
            target.setdefault(dimension, Decimal(str(price_per_unit)))
        for dimension in lookup_dimensions:
            if dimension in org_prices:
                paid_usd_by_dimension[dimension] = org_prices[dimension]
            elif dimension in default_prices:
                paid_usd_by_dimension[dimension] = default_prices[dimension]

    billing_config = None
    if config_module is not None:
        try:
            billing_config = config_module.BillingConfig.get()
        except config_module.BillingConfigError:
            logger.warning(
                "billing_config_unavailable_for_run_cost dimensions=%s",
                lookup_dimensions,
                exc_info=True,
            )

    for dimension in lookup_dimensions:
        paid_unit_usd = paid_usd_by_dimension.get(dimension, Decimal("0"))
        divisor = Decimal("1")
        if billing_config is not None:
            if paid_unit_usd <= 0:
                paid_unit_usd = next(
                    (
                        Decimal(str(tier.price_per_unit))
                        for tier in billing_config.get_pricing_tiers(dimension)
                        if Decimal(str(tier.price_per_unit)) > 0
                    ),
                    Decimal("0"),
                )
            try:
                dimension_config = billing_config.get_dimension(dimension)
                divisor = Decimal(str(dimension_config.native_to_display_divisor))
            except KeyError:
                divisor = Decimal("1")
        if paid_unit_usd > 0 and divisor > 0:
            rates[dimension] = (paid_unit_usd / divisor) / CREDIT_USD

    return rates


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
