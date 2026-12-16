"""Synchronous task cost accounting, independent of optional EE metering.

The EE ledger consumes events asynchronously, in credits, without task/entry
ownership. Use its billable event identity here, but keep evaluator USD and
incurred time locally so the next task gate sees the charge immediately.
"""

import json  # noqa: I001
from decimal import Decimal, InvalidOperation
from uuid import NAMESPACE_URL, uuid4, uuid5

from django.utils import timezone

_LEDGER_NAMESPACE = uuid5(NAMESPACE_URL, "futureagi:eval-task-cost-ledger")


def _ee_usage_available():
    try:
        import ee.usage.schemas.events  # noqa: F401
    except ImportError:
        return False
    return True


def ledger_fallback_id(step):
    """A deterministic ledger id for ``step`` when EE is absent, else None.

    With EE the ledger shares the usage event id exactly, including a fresh id
    when EE cannot derive one. Without EE nothing is billed, but a retried
    step must still be recorded once. None when a part of the step is unknown.
    """
    if _ee_usage_available() or not isinstance(step, dict):
        return None
    parts = []
    for key in ("evaluated", "run", "evaluator"):
        value = step.get(key)
        values = value if isinstance(value, tuple | list) else (value,)
        rendered = ["" if item is None else str(item) for item in values]
        if not any(rendered):
            return None
        parts.append(rendered)
    return str(uuid5(_LEDGER_NAMESPACE, json.dumps(parts, separators=(",", ":"))))


def ledger_run_id(step):
    """The task ledger's billable identity for one evaluation step."""
    if _ee_usage_available():
        from model_hub._compat.eval_usage_step import step_event_id

        return step_event_id(step)
    return ledger_fallback_id(step)


def billable_eval_cost(cost, evaluator=None):
    """Server-priced USD shared by task accounting and evaluation billing.

    Jev uses only the configured flat fee; other evaluators add that fee to
    their reported (or token-priced) cost. Without EE there is no platform fee.
    Missing/invalid paid costs stay unknown rather than becoming fee-only runs.
    """
    try:
        from ee.usage.services.config import BillingConfig
    except ImportError:
        return cost
    try:
        from sdk.utils.helpers import _is_jev_evaluator

        fee = Decimal(str(BillingConfig.get().get_eval_per_run_fee()))
        if _is_jev_evaluator(evaluator):
            amount = fee
        else:
            amount = Decimal(str(cost["total_cost"]))
            if not amount.is_finite() or amount < 0:
                return None
            amount += fee
        if not amount.is_finite() or amount < 0:
            return None
        return {"total_cost": amount}
    except Exception:  # noqa: BLE001
        # Config/pricing failures must not silently lower recorded spend.  # noqa: BLE001
        return None


def record_eval_cost(cost, *, billable_run_id=None, owner=None):
    """Append once; never replace a previous execution's cost or timestamp.

    Missing/invalid amounts are retained as unknown, including for a paid
    evaluator that returned no cost. Only an explicit finite zero is free.
    """
    from tracer.services.eval_tasks.entries import engine_cost_owner

    if owner is None:
        owner = engine_cost_owner()
    if owner is None:
        return
    try:
        from tracer.models.eval_task import EvalTaskCost
    except ImportError:
        return None

    amount = None
    if isinstance(cost, dict) and cost.get("total_cost") is not None:
        try:
            candidate = Decimal(str(cost["total_cost"]))
            if candidate.is_finite() and 0 <= candidate < Decimal("1e12"):
                amount = candidate
        except (InvalidOperation, ValueError, TypeError):
            pass
    task_id, entry_id = owner
    EvalTaskCost.objects.using("default").get_or_create(
        # Without a stable step, billing itself creates a new event per call.
        billable_run_id=billable_run_id or uuid4(),
        defaults={
            "task_id": task_id,
            "entry_id": entry_id,
            "cost": amount,
            "incurred_at": timezone.now(),
        },
    )


def composite_evaluator_cost(evaluator, model):
    """Use the same token-price fallback as composite-child billing.

    An absent amount is not a known zero. A pricing failure must leave missing
    cost unknown rather than manufacturing a free child execution.
    """
    cost = getattr(evaluator, "cost", None)
    if isinstance(cost, dict) and cost.get("total_cost"):
        return cost
    tokens = getattr(evaluator, "token_usage", None)
    if tokens:
        try:
            from agentic_eval.core_evals.fi_utils.token_count_helper import (
                calculate_total_cost,
            )

            fallback = calculate_total_cost(model, tokens)
            if fallback.get("total_cost"):
                return fallback
        except Exception:  # noqa: BLE001
            # Cost uncertainty is recorded as such; it cannot allow the gate.  # noqa: BLE001
            return None
        # A zero fallback cannot turn an absent reported amount into a known
        # zero. Preserve an explicit zero, including empty token counters.
    return cost
