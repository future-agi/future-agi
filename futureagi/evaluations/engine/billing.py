"""What an eval run is charged for its model calls.

A run whose judge called the model only with the customer's own key is sent the
per-run fee alone: the customer pays the provider for the tokens.
"""

from collections.abc import Mapping
from typing import Any

from agentic_eval.core_evals.fi_utils.token_count_helper import (
    cost_is_unknown,
    known_total_cost,
)

# Added to the usage event of a run sent the per-run fee alone.
OWN_KEY_EVENT_PROPERTIES = {"eval_charge": "fee_only"}


def paid_with_own_key(evaluator: Any) -> bool:
    """Whether the evaluator that ran says all its calls used the caller's key."""
    ran_only_on_own_key = getattr(evaluator, "ran_only_on_own_key", None)
    return callable(ran_only_on_own_key) and ran_only_on_own_key() is True


def is_code_check(eval_template: Any, evaluator: Any) -> bool:
    """Whether a run is a code check and not a judge run.

    What the template runs decides, never its name: a judge may be called
    ``contains``. A function eval made from a system one keeps the ``llm`` type
    that a template has by default.
    """
    from sdk.utils.helpers import _is_deterministic_code_eval, template_runs_code

    return template_runs_code(eval_template) or _is_deterministic_code_eval(
        evaluator=evaluator
    )


def eval_llm_cost(
    cost: Mapping[str, Any] | None, evaluator: Any, **log_fields: Any
) -> tuple[float, bool]:
    """The model cost to charge for a run, and whether its price is unknown."""
    if paid_with_own_key(evaluator):
        return 0.0, False
    return known_total_cost(cost, **log_fields), cost_is_unknown(cost)


def own_key_fee_event(evaluator: Any, properties: dict[str, Any]) -> dict[str, Any]:
    """``UsageEvent`` fields for a sender that sends no amount of its own.

    A run on the caller's own key is sent the per-run fee as its amount. Any
    other run keeps the event's default amount.
    """
    if not paid_with_own_key(evaluator):
        return {"properties": properties}
    try:
        from ee.usage.services.config import BillingConfig
    except ImportError:
        return {"properties": properties}
    config = BillingConfig.get()
    fee = config.get_eval_per_run_fee()
    return {
        "amount": config.calculate_ai_credits(fee),
        "properties": {
            **properties,
            "raw_cost_usd": str(fee),
            **OWN_KEY_EVENT_PROPERTIES,
        },
    }
