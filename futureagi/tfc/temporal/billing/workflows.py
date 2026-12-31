"""Workflows for billing operations.

``MonthlyClosingWorkflow`` runs once per month, started by the
``monthly-closing`` Temporal schedule (cron ``0 0 1 * *``). It locks the
closing period to ``workflow.now()`` — the deterministic, replay-safe
clock fixed at workflow start — and passes that period explicitly to
``monthly_closing_activity``. Wall-clock derivation inside the activity
would otherwise depend on the worker pod's local clock at execution
time, which is fragile across worker clock skew and across activity
retries that span midnight UTC of the 1st.

The run of the next month closes the next month, so this one also repeats the
organizations it could not close, such as those whose Stripe subscription could
not be read. It fails when organizations are left over, for staff to look at.
"""

from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError

with workflow.unsafe.imports_passed_through():
    from tfc.temporal.billing.types import (
        MonthlyClosingInput,
        MonthlyClosingOutput,
        MonthlyInvoiceInput,
        MonthlyInvoiceOutput,
    )


CLOSING_RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=30),
    maximum_interval=timedelta(minutes=10),
    maximum_attempts=5,
    backoff_coefficient=2.0,
)

# Close together at first: Stripe may close its own invoice soon after the 1st.
REPEAT_AFTER = (
    timedelta(minutes=5),
    timedelta(minutes=15),
    timedelta(minutes=40),
    timedelta(hours=2),
    timedelta(hours=6),
    timedelta(hours=24),
)


def _previous_period(fire) -> str:
    if fire.month == 1:
        return f"{fire.year - 1}-12"
    return f"{fire.year}-{fire.month - 1:02d}"


@workflow.defn
class MonthlyClosingWorkflow:
    @workflow.run
    async def run(self) -> MonthlyClosingOutput:
        period = _previous_period(workflow.now())
        closing = await self._activity(
            "monthly_closing_activity",
            MonthlyClosingInput(period=period),
            MonthlyClosingOutput,
        )
        for pause in REPEAT_AFTER:
            if not closing.retry_org_ids:
                break
            await workflow.sleep(pause)
            again = await self._activity(
                "generate_monthly_invoices_activity",
                MonthlyInvoiceInput(
                    period=closing.period, org_ids=closing.retry_org_ids
                ),
                MonthlyInvoiceOutput,
            )
            closing.invoices_created += again.invoices_created
            closing.invoices_skipped += again.invoices_skipped
            closing.errors += again.errors - len(closing.retry_org_ids)
            closing.retry_org_ids = again.retry_org_ids
        if closing.errors:
            raise ApplicationError(
                f"{closing.errors} organization(s) have no finished invoice for "
                f"{closing.period}. The worker log names them: "
                "invoice_generation_failed, invoice_v2_meter_retry_failed.",
                non_retryable=True,
            )
        return closing

    async def _activity(self, name: str, argument: Any, result_type: type) -> Any:
        return await workflow.execute_activity(
            name,
            argument,
            result_type=result_type,
            start_to_close_timeout=timedelta(hours=2),
            # The activity heartbeats on a timer and before each organization,
            # so slow reset or Stripe work stays alive. On cancellation queued
            # heartbeats are dropped and the invoice loop raises CancelledError
            # at its next organization boundary, never mid-organization.
            heartbeat_timeout=timedelta(minutes=5),
            retry_policy=CLOSING_RETRY_POLICY,
        )


__all__ = ["MonthlyClosingWorkflow"]
