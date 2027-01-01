"""Eval-task cost ledger: what each task entry's evaluator execution cost.

``spend_gate`` reads these rows before every run of a task that has a weekly
spend limit. They are written synchronously at the evaluator boundary, so the
next entry's gate sees a charge at once; the usage pipeline is asynchronous
and is not keyed by task or entry.
"""

import json
from decimal import Decimal, InvalidOperation
from uuid import NAMESPACE_URL, uuid5

import structlog
from django.utils import timezone

from evaluations.engine.billing import paid_with_own_key

logger = structlog.get_logger(__name__)

_LEDGER_NAMESPACE = uuid5(NAMESPACE_URL, "futureagi:eval-task-cost-ledger")
_MAX_AMOUNT = Decimal("1e12")


def ledger_run_id(owner, custom_eval_config_id, run=None):
    """The ledger id of one execution of one eval config for a task entry.

    ``run`` is the claim the execution runs under (the entry's run epoch).
    Recording the same execution again gives the same id, so it is one row.
    Every claim of an entry is a new execution that is billed again (a
    reconcile requeue after an edit, a requeue after a lost worker), so it is
    recorded again; a Recalculate or a Delete & rerun is a new entry.
    """
    task_id, entry_id = owner
    run_key = run.isoformat() if hasattr(run, "isoformat") else str(run or "")
    parts = [str(task_id), str(entry_id), run_key, str(custom_eval_config_id or "")]
    return uuid5(_LEDGER_NAMESPACE, json.dumps(parts, separators=(",", ":")))


def _amount(value):
    """``value`` as a finite, non-negative Decimal, or None."""
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not amount.is_finite() or amount < 0 or amount >= _MAX_AMOUNT:
        return None
    return amount


def billable_eval_cost(cost, evaluator=None, *, org_id=None):
    """USD charged for one evaluator execution, or None when it is unknown.

    The same amount the usage event bills ``org_id``'s plan: the evaluator's
    reported cost plus the per-run eval fee, or the fee alone for a Jev
    evaluator and for a judge that ran on the customer's own key, whatever its
    cost says, with the markup of a plan from before Pricing V2. Without the
    billing module there is no fee and the reported cost is the charge (nothing
    on the customer's own key). An evaluator that reports no cost (code and
    local evaluators) costs the fee. A model with no known price, or an invalid
    amount, is unknown rather than free, and so is a failure reading the fee.
    """
    own_key = paid_with_own_key(evaluator)
    try:
        from ee.usage.services.config import BillingConfig
    except ImportError:
        return Decimal("0") if own_key else _reported_cost(cost)
    try:
        from sdk.utils.helpers import _is_jev_evaluator

        is_jev = _is_jev_evaluator(evaluator)
        is_managed_jev = (
            is_jev
            and getattr(getattr(evaluator, "client", None), "is_managed", False) is True
        )
        fee_only = own_key or (is_jev and not is_managed_jev)
        reported = Decimal("0") if fee_only else _reported_cost(cost)
        if reported is None:
            return None
        fee = _amount(BillingConfig.get().get_eval_per_run_fee())
        if fee is None:
            return None
        usd = reported + fee
        if org_id is None:
            return usd
        from ee.usage.services.plan_credits import billed_credits

        per_dollar = billed_credits(org_id, 100.0, properties={"raw_cost_usd": 1})
        return usd * Decimal(str(per_dollar)) / 100
    except Exception as exc:  # noqa: BLE001 - fail closed on any fee read error
        # A pricing failure must not record a lower spend than was charged. The
        # unknown cost closes a limited task's gate for the week, so say why.
        logger.warning("eval_task_cost_fee_unreadable", error_type=type(exc).__name__)
        return None


def _reported_cost(cost):
    """The cost an evaluator reported, or None when it is unknown."""
    from agentic_eval.core_evals.fi_utils.token_count_helper import cost_is_unknown

    if cost is not None and not isinstance(cost, dict):
        return None
    if cost_is_unknown(cost):
        return None
    total = (cost or {}).get("total_cost")
    return Decimal("0") if total is None else _amount(total)


def record_eval_cost(amount, *, custom_eval_config_id, owner=None, run=None):
    """Record ``amount`` USD for one execution of a task entry, once.

    ``owner`` is ``(task_id, entry_id)`` and ``run`` the execution's claim;
    without an owner, the entry and claim the eval-task engine is running, and
    nothing is recorded outside the engine. A row already recorded for the
    same execution and config is kept as it is: its cost and time are never
    replaced. None records an unknown cost, which keeps a limited task's
    spend gate closed for the week.
    """
    if owner is None:
        from tracer.services.eval_tasks.entries import (
            engine_cost_owner,
            engine_run_epoch,
        )

        owner, run = engine_cost_owner(), engine_run_epoch()
    if owner is None:
        return None
    from tracer.models.eval_task import EvalTaskCost

    task_id, entry_id = owner
    row, _ = EvalTaskCost.objects.using("default").get_or_create(
        billable_run_id=ledger_run_id(owner, custom_eval_config_id, run),
        defaults={
            "task_id": task_id,
            "entry_id": entry_id,
            "cost": None if amount is None else _amount(amount),
            "incurred_at": timezone.now(),
        },
    )
    return row
