"""The unit an API caller counts simulation credits in.

The platform stores and enforces run limits and Epoch budgets in $1.00 credits. A
request that names no unit counts in credits of $0.01: the amounts it sends are read
so, and the amounts of its answer are given so, which keeps a script, a CI job or an
MCP client at the dollars it was written for. A request with the header
``X-FI-Credit-Unit: usd_1``, as the web app sends it (frontend/src/utils/axios.js),
counts in $1.00 credits both ways.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from contextvars import ContextVar
from decimal import Decimal
from typing import Any

CREDIT_UNIT_HEADER = "X-FI-Credit-Unit"
DOLLAR_CREDIT_UNIT = "usd_1"
CENT_CREDITS_PER_USD = 100
CREDIT_UNIT_HELP = (
    "100 credits are $1.00. In a request with the header "
    f"{CREDIT_UNIT_HEADER}: {DOLLAR_CREDIT_UNIT}, 1 credit is $1.00."
)

# The objects of an answer that hold credit amounts, by the name they have in it. Only
# these are read, so a customer's own data in the same answer is never changed.
_CONTAINERS = frozenset(
    {
        "agent",
        "agent_constraints",
        "agent_definition_detail",
        "blocked",
        "build_estimate",
        "candidates",
        "check_runs",
        "cost",
        "defaults",
        "epoch_constraints",
        "epoch_defaults",
        "evaluations",
        "execution",
        "failure",
        "limits",
        "quotas",
        "recheck_preview",
        "regrade_available",
        "request",
        "result",
        "results",
        "runs",
        "selected",
        "suggested",
        "usage_limit",
        "variations_blocked",
    }
)
_AMOUNTS = frozenset(
    {
        "budget_credits",
        "budget_credits_max",
        "committed_credits",
        "continued_from_budget_credits",
        "cost_credits",
        "credits_per_run",
        "lineage_budget_credits",
        "lineage_spent_credits",
        "max_allowed",
        "max_credits",
        "max_run_credits",
        "monthly_spend_credits",
        "monthly_spend_limit_credits",
        "remaining_spend_credits",
        "spent_credits",
    }
)
# A run's cost with the lines of its breakdown, or an estimate. Their amounts have names
# that other parts of an answer use for something else.
_COSTS = frozenset({"build_estimate", "cost", "recheck_preview", "regrade_available"})
_COST_CONTAINERS = _CONTAINERS | {"by_action"}
_COST_AMOUNTS = _AMOUNTS | {
    "credits",
    "estimated_credits",
    "final_credits",
    "high",
    "late_usage_credits",
    "low",
    "memory_rate_credits",
    "per_call_high",
    "per_call_low",
    "rate_credits",
}
# The refusals that name a credit amount, in their fields and in their text.
_REFUSALS = frozenset(
    {
        "RUN_CREDIT_LIMIT",
        "fix_attempt_too_large",
        "fix_budget_below_hold",
        "fix_budget_cap_exceeded",
        "fix_budget_too_low",
        "fix_org_spend_cap_exceeded",
        "run_limit_over_policy",
        "run_limit_reached",
        "run_limit_too_low",
    }
)
_REFUSAL_AMOUNTS = _AMOUNTS | {
    "current_usage",
    "limit",
    "limit_credits",
    "remaining_credits",
    "requested_credits",
    "used_credits",
}
_AMOUNT_IN_TEXT = re.compile(r"\d[\d,]*(?:\.\d+)?(?=(?:-| )credits?\b)")

# Whether the view that answers now has a caller that counts in $0.01 credits.
_ANSWERS_IN_CENT_CREDITS: ContextVar[bool] = ContextVar(
    "simulate_answers_in_cent_credits", default=False
)


def sends_dollar_credits(request: Any) -> bool:
    """Whether ``request`` counts in $1.00 credits; False for none."""
    headers = getattr(request, "headers", None) or {}
    return headers.get(CREDIT_UNIT_HEADER) == DOLLAR_CREDIT_UNIT


def credit_unit_context(request: Any) -> dict[str, Any]:
    """The serializer context that a credit amount in a request is read with."""
    return {"request": request}


def _cent_credits(value: Any) -> Any:
    """A $1.00-credit amount in $0.01 credits. What is no number stays: a refused field
    has its error under the field's name."""
    if isinstance(value, bool) or not isinstance(value, int | float | Decimal):
        return value
    amount = Decimal(str(value)) * CENT_CREDITS_PER_USD
    return int(amount) if amount == amount.to_integral_value() else float(amount)


def _cent_credits_text(text: str) -> str:
    return _AMOUNT_IN_TEXT.sub(
        lambda found: f"{_cent_credits(Decimal(found.group().replace(',', ''))):,}",
        text,
    )


def in_cent_credits(data: Any, *, in_cost: bool = False) -> Any:
    """``data``, a part of an answer, with its credit amounts in $0.01 credits."""
    if isinstance(data, list | tuple):
        return [in_cent_credits(one, in_cost=in_cost) for one in data]
    if not isinstance(data, Mapping):
        return data
    codes = (data.get("error"), data.get("code"), data.get("error_code"))
    refusal = any(isinstance(code, str) and code in _REFUSALS for code in codes)
    if refusal:
        amounts = _REFUSAL_AMOUNTS
    else:
        amounts = _COST_AMOUNTS if in_cost else _AMOUNTS
    containers = _COST_CONTAINERS if in_cost else _CONTAINERS
    shown: dict[str, Any] = {}
    for key, value in data.items():
        if key in amounts:
            unlimited = key == "monthly_spend_limit_credits" and value == -1
            shown[key] = value if unlimited else _cent_credits(value)
        elif key in containers:
            shown[key] = in_cent_credits(value, in_cost=in_cost or key in _COSTS)
        elif refusal and key in ("message", "reason") and isinstance(value, str):
            shown[key] = _cent_credits_text(value)
        else:
            shown[key] = value
    return shown


def shown_credit_places() -> int:
    """The decimal places an answer's amounts in $1.00 credits are rounded to: a
    hundredth of the credit its caller counts in."""
    return 4 if _ANSWERS_IN_CENT_CREDITS.get() else 2


class CallersCreditUnitMixin:
    """A view whose answers give credit amounts in the unit its caller counts in."""

    def dispatch(self, request, *args, **kwargs):
        in_cents = _ANSWERS_IN_CENT_CREDITS.set(not sends_dollar_credits(request))
        try:
            return super().dispatch(request, *args, **kwargs)  # type: ignore[misc]
        finally:
            _ANSWERS_IN_CENT_CREDITS.reset(in_cents)

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(  # type: ignore[misc]
            request, response, *args, **kwargs
        )
        data = getattr(response, "data", None)
        if data is not None and not sends_dollar_credits(request):
            response.data = in_cent_credits(data)
        return response
