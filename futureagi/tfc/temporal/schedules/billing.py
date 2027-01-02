"""Billing Temporal activities and schedules.

Schedules: budget catch-up (15 min), the check that usage is being counted (5 min),
monthly closing (``0 0 1 * *``), and hourly scoped-credit refill sweep (Startup Plan
& custom contracts).
Cloud deployments also register declarative schedules returned by
``ee.cloud.temporal.get_schedules()`` (e.g. ``ScopedCreditRefillWorkflow``,
``ContractInvoicingWorkflow``).
Dunning is owned by Stripe Revenue Recovery — no scheduled checks here.
Meter events fire at invoice-close inside the monthly closing activity —
no hourly catch-up. The usage consumer is a separate long-lived
workflow, not a schedule; ``usage-counting-check`` starts it again when it has ended.
"""

from collections.abc import Mapping
from datetime import UTC, datetime
from importlib import import_module
from typing import Any

import structlog

from tfc.ee_loader import USAGE_TEMPORAL_MODULES
from tfc.temporal.drop_in import temporal_activity
from tfc.temporal.schedules.config import ScheduleConfig

logger = structlog.get_logger(__name__)


def _monthly_closing_workflow() -> Any:
    """Lazy import — workflow module pulls in temporalio's sandbox guards."""
    from tfc.temporal.billing.workflows import MonthlyClosingWorkflow

    return MonthlyClosingWorkflow


@temporal_activity(time_limit=300, queue="default")
def evaluate_budgets_catchup_activity():
    """Evaluate the active budgets that still have something to do this period.

    Called every 15 minutes by Temporal schedule. Catches budgets missed by consumer:
    - Consumer was down when threshold crossed
    - Budget created after usage already exceeded threshold
    - total_spend scope budgets (require BillingEngine cost calculation)
    - A warning or pause that was in force and got lost: its Redis flag is set again
    - A warning or pause that no budget holds any more: its Redis flag is removed
    """
    try:
        from ee.usage.models.usage import UsageBudget
    except ImportError:
        UsageBudget = None
    try:
        from ee.cloud.billing.budget_enforcement import (
            evaluate_budgets_catchup,
            evaluate_total_spend_budget,
        )
    except ImportError:
        evaluate_budgets_catchup = None
        evaluate_total_spend_budget = None

    try:
        from ee.cloud.billing.budget_enforcement import flagged_budget_scopes
    except ImportError:
        flagged_budget_scopes = None  # an older billing package

    if evaluate_budgets_catchup is None or evaluate_total_spend_budget is None:
        # Budget enforcement lives in the private cloud overlay (ee/cloud/),
        # absent from OSS/self-hosted images. Skip instead of calling None per
        # org every 15 min and spamming the failure log.
        logger.info("budget_catchup_skipped_billing_is_cloud_only")
        return

    period = datetime.now(tz=UTC).strftime("%Y-%m")

    active_budgets = (
        UsageBudget.objects.filter(
            is_active=True,
            deleted=False,
        )
        # A notify budget is done once it fired. The others hold a flag that has
        # to stay for as long as the limit is reached.
        .exclude(last_triggered_period=period, action="notify")
        .values_list("organization_id", "scope")
        .distinct()
    )

    due = {(str(org_id), scope) for org_id, scope in active_budgets}
    flagged = set()
    if flagged_budget_scopes is not None:
        try:
            # Also those whose last budget was removed: nothing else visits them.
            flagged = flagged_budget_scopes()
        except Exception:
            logger.exception("budget_catchup_flags_unreadable", period=period)

    evaluated = 0
    for org_id, scope in sorted(due | flagged):
        try:
            if scope == "total_spend" and (org_id, scope) not in flagged:
                evaluate_total_spend_budget(str(org_id), period)
            else:
                evaluate_budgets_catchup(str(org_id), scope, period)
            evaluated += 1
        except Exception:
            logger.exception(
                "budget_catchup_evaluation_failed",
                org_id=str(org_id),
                scope=scope,
                period=period,
            )

    return {"evaluated": evaluated, "period": period}


@temporal_activity(time_limit=120, queue="tasks_s", max_retries=0)
def check_usage_counting_activity():
    """Start the usage consumer again when it has ended, and raise the alarm when
    usage waits to be counted. Not retried: the next look comes in five minutes."""
    from ee.usage.services.usage_counting_check import check_usage_counting

    return check_usage_counting()


@temporal_activity(time_limit=1800, queue="default")
def refill_monthly_scoped_credits_activity():
    """Refill all due active scoped credit grants idempotently (hourly sweep).

    Runs on both self-hosted EE and Cloud deployments so Startup Plan and custom
    contract scoped credits always refill on schedule without relying on manual
    admin triggers.
    """
    from ee.usage.tasks.scoped_credits import run_monthly_scoped_credit_refills

    return run_monthly_scoped_credit_refills()


@temporal_activity(time_limit=1800, queue="default")
def expire_promotional_credits_activity():
    """Expire unspent balances of expired promotional managed-credit grants (daily sweep)."""
    from ee.usage.tasks.promotional_credits import run_promotional_credit_expiry

    return run_promotional_credit_expiry()


def get_ee_cloud_schedules() -> list[ScheduleConfig]:
    """Load optional Cloud billing schedules from ``ee.cloud.temporal.get_schedules()``.

    Returns an empty list when ``ee.cloud.temporal`` is absent (OSS / self-hosted).
    Re-raises ``ModuleNotFoundError`` for unrelated broken dependencies inside
    an installed cloud package so packaging errors are never masked.
    """
    raw_schedules: list[Any] = []
    for module_name in USAGE_TEMPORAL_MODULES:
        try:
            temporal_module = import_module(module_name)
        except ModuleNotFoundError as exc:
            if not exc.name or not (
                module_name == exc.name or module_name.startswith(f"{exc.name}.")
            ):
                raise
            continue
        get_schedules = getattr(temporal_module, "get_schedules", None)
        if callable(get_schedules):
            raw_schedules = list(get_schedules() or [])
            break

    converted: list[ScheduleConfig] = []
    for item in raw_schedules:
        if isinstance(item, ScheduleConfig):
            converted.append(item)
            continue
        if not isinstance(item, Mapping):
            continue
        schedule_id = str(item.get("schedule_id") or "").strip()
        if not schedule_id:
            continue
        workflow_cls = item.get("workflow") or item.get("workflow_class")
        activity_name = str(
            item.get("activity_name")
            or (
                getattr(workflow_cls, "__name__", "")
                if workflow_cls is not None
                else ""
            )
            or schedule_id
        )
        converted.append(
            ScheduleConfig(
                schedule_id=schedule_id,
                activity_name=activity_name,
                interval_seconds=int(item.get("interval_seconds") or 0),
                cron_expression=item.get("cron_expression"),
                jitter_seconds=int(item.get("jitter_seconds") or 0),
                catchup_window_seconds=int(item.get("catchup_window_seconds") or 0),
                queue=str(item.get("queue") or "default"),
                description=item.get("description")
                or f"EE Cloud schedule ({schedule_id})",
                workflow_class=workflow_cls,
            )
        )
    return converted


BILLING_SCHEDULES: list[ScheduleConfig] = [
    # sync-usage-to-db: REMOVED — now runs inside UsageConsumerWorkflow (every 60s)
    ScheduleConfig(
        schedule_id="budget-catchup",
        activity_name="evaluate_budgets_catchup_activity",
        interval_seconds=900,
        queue="default",
        description="Evaluate budgets missed by consumer (every 15 min)",
    ),
    ScheduleConfig(
        schedule_id="usage-counting-check",
        activity_name="check_usage_counting_activity",
        interval_seconds=300,
        # Not the queue of the usage consumer: see usage_counting_check.py.
        queue="tasks_s",
        description=(
            "Check that usage is being counted: start the usage consumer again when "
            "it has ended, raise the alarm when usage waits (every 5 min)"
        ),
    ),
    ScheduleConfig(
        schedule_id="scoped-credit-refill-hourly",
        activity_name="refill_monthly_scoped_credits_activity",
        interval_seconds=3600,
        queue="default",
        description=(
            "Refill due monthly scoped credit grants for Startup Plan and custom "
            "contracts (idempotent hourly sweep)"
        ),
    ),
    ScheduleConfig(
        schedule_id="promotional-credit-expiry-daily",
        activity_name="expire_promotional_credits_activity",
        cron_expression="0 1 * * *",
        queue="default",
        description=(
            "Expire unspent balances of expired promotional managed-credit grants "
            "(idempotent daily sweep)"
        ),
    ),
    ScheduleConfig(
        schedule_id="monthly-closing",
        activity_name="monthly_closing_activity",
        cron_expression="0 0 1 * *",
        catchup_window_seconds=7 * 86400,
        queue="tasks_s",
        description=(
            "Flush closing-period Redis usage to UsageSummary, then generate "
            "invoices for all paid orgs."
        ),
        workflow_class=_monthly_closing_workflow(),
    ),
]
