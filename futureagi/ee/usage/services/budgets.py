"""Pause budgets against what a step is about to cost.

A pause budget blocks usage once it is crossed: the billing consumer counts
an event, sees the dimension's usage past the budget and sets the pause flag
that ``check_usage`` refuses on (budget enforcement, in the Cloud overlay's
ee/cloud/billing/budget_enforcement.py). That happens after the usage is
counted, so one step that starts under the budget runs whole, however far
past it that takes the usage. A caller that knows what a step will cost
also asks ``with_pause_budgets``, and a step that would take the usage past
an active pause budget is refused before it starts.

A precheck, not a reservation: steps started together can cross a budget
together. ``total_spend`` budgets (priced by the Cloud overlay's billing
engine) are left to budget enforcement.
"""

from __future__ import annotations

from django.db import DatabaseError
from redis.exceptions import RedisError

from ee.usage.schemas.events import CheckResult
from ee.usage.services.config import BillingConfig
from ee.usage.services.emitter import get_redis
from ee.usage.services.metering import _get_current_period

# A step that would take usage past an active pause budget. ``limit`` is the
# budget and ``current_usage`` the usage so far, in native units, so what is
# left reads as for FREE_TIER_LIMIT.
BUDGET_LIMIT = "BUDGET_LIMIT"
FREE_TIER_LIMIT = "FREE_TIER_LIMIT"


def _left(result: CheckResult) -> float:
    return max(0.0, float(result.limit or 0) - float(result.current_usage or 0))


def _ai_feature_budget_refusal(
    org_id: str, amount_credits: float
) -> CheckResult | None:
    """Check the V2 USD budget even when the legacy billing catalog omits it."""
    from ee.usage.models.usage import UsageBudget

    thresholds = list(
        UsageBudget.objects.filter(
            organization_id=org_id,
            scope="ai_feature_usd",
            action="pause",
            is_active=True,
        ).values_list("threshold_value", flat=True)
    )
    if not thresholds:
        return None
    usage_key = f"usage:{org_id}:ai_feature_usd:{_get_current_period()}"
    current_usd = float(get_redis().get(usage_key) or 0)
    limit_usd = float(min(thresholds))
    amount_usd = amount_credits * 0.01
    if current_usd + amount_usd <= limit_usd + 1e-9:
        return None
    # Tracer-facing AI quotes are expressed in credit-cents. Keep the Redis
    # counter and configured threshold in USD, then convert only the refusal
    # payload so callers can render the same unit as ``ai_credits``.
    return CheckResult(
        allowed=False,
        error_code=BUDGET_LIMIT,
        reason="Your AI feature budget limit doesn't cover this. Raise or remove it to continue.",
        dimension="ai_credits",
        current_usage=current_usd * 100,
        limit=limit_usd * 100,
    )


def pause_budget_refusal(
    org_id: str, dimension: str, amount: float
) -> CheckResult | None:
    """BUDGET_LIMIT when ``amount`` (native units of ``dimension``) would take
    this period's usage past the lowest active pause budget on it, else None.
    For ``ai_feature_usd`` the amount is in AI credits, as every caller
    quotes it, and so is the refusal. Reads the budgets from the database and
    the usage from the counter ``check_usage`` reads. Raises when either
    can't be read."""
    if not dimension or not amount or amount <= 0:
        return None
    if dimension == "ai_feature_usd":
        return _ai_feature_budget_refusal(org_id, amount)
    from ee.usage.models.usage import UsageBudget

    thresholds = list(
        UsageBudget.objects.filter(
            organization_id=org_id,
            scope=dimension,
            action="pause",
            is_active=True,
        ).values_list("threshold_value", flat=True)
    )
    if not thresholds:
        return None
    dim_config = BillingConfig.get().get_dimension(dimension)
    # Budgets are set in display units; the counter is in native ones.
    limit = float(min(thresholds)) * dim_config.native_to_display_divisor
    usage_key = f"usage:{org_id}:{dimension}:{_get_current_period()}"
    current = float(get_redis().get(usage_key) or 0)
    # An organization counted under the Pricing V2 names keeps this meter for its
    # budgets alone (budget_enforcement.kept_meter_usage_key).
    current += float(get_redis().get(f"budget_{usage_key}") or 0)
    # Budget enforcement pauses once usage is past the budget, not at it.
    if current + amount <= limit + 1e-9:
        return None
    return CheckResult(
        allowed=False,
        error_code=BUDGET_LIMIT,
        reason=(
            f"Your budget limit for {dim_config.display_name} doesn't cover "
            "this. Raise or remove it to continue."
        ),
        dimension=dimension,
        current_usage=current,
        limit=limit,
    )


def with_pause_budgets(
    org_id: str,
    result: CheckResult,
    amount: float,
    *,
    event_type: str | None = None,
):
    """``check_usage``'s ``result`` for ``amount``, with the organization's
    pause budgets applied: a step it allows that would cross a pause budget
    is refused with BUDGET_LIMIT. Where the free tier refuses too, the
    refusal that leaves less is the one reported, so what is left, and the
    largest step that fits, are right. Raises when the budgets can't be
    read."""
    if not (result.allowed or result.error_code == FREE_TIER_LIMIT):
        return result
    dimension = getattr(result, "dimension", "")
    # Jev is counted as eval-judge runs: an AI feature budget never blocks it,
    # even where a mixed legacy/V2 catalog gives its event that dimension.
    if event_type == "jev_evaluator" and dimension == "ai_feature_usd":
        return result
    budget = pause_budget_refusal(org_id, dimension, amount)
    # Pricing V2 AI feature budgets are denominated in USD while callers of
    # this helper commonly pass AI credits (one credit is one cent). Check the
    # USD dimension too so an AI feature cannot run past its configured pause
    # budget merely because the legacy ai_credits dimension allowed it.
    if budget is None and dimension == "ai_credits" and event_type != "jev_evaluator":
        try:
            budget = _ai_feature_budget_refusal(org_id, amount)
        except (
            AttributeError,
            DatabaseError,
            OverflowError,
            RedisError,
            TypeError,
            ValueError,
        ):
            budget = None
    if budget is None:
        return result
    if result.allowed:
        return budget
    left = _left(result)
    if dimension == "ai_feature_usd":
        # That budget's refusal is in credits, billing's own answer in USD.
        left *= 100
    if _left(budget) < left:
        return budget
    return result
