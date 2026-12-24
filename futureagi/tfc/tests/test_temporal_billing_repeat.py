"""The monthly closing repeats the organizations it could not close.

The next scheduled run closes the next month, so nobody else covers them.
"""

import os
import sys
from types import ModuleType, SimpleNamespace
from uuid import uuid4

import pytest
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from tfc.temporal.billing import activities
from tfc.temporal.billing.types import (
    MonthlyClosingInput,
    MonthlyClosingOutput,
    MonthlyInvoiceInput,
    MonthlyInvoiceOutput,
)
from tfc.temporal.billing.workflows import REPEAT_AFTER, MonthlyClosingWorkflow


async def _close(closing, repeats):
    """Run the real workflow; returns its result or failure, and the repeats."""
    calls = []

    @activity.defn(name="monthly_closing_activity")
    async def close(input: MonthlyClosingInput) -> MonthlyClosingOutput:
        return MonthlyClosingOutput(
            period="2027-01", closed_period=input.period, **closing
        )

    @activity.defn(name="generate_monthly_invoices_activity")
    async def repeat(input: MonthlyInvoiceInput) -> MonthlyInvoiceOutput:
        calls.append((input.period, input.org_id, input.org_ids))
        return MonthlyInvoiceOutput(**repeats[min(len(calls), len(repeats)) - 1])

    options = {}
    if path := os.environ.get("TEMPORAL_TEST_SERVER"):
        options["test_server_existing_path"] = path
    async with await WorkflowEnvironment.start_time_skipping(**options) as env:
        queue = f"billing-repeat-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[MonthlyClosingWorkflow],
            activities=[close, repeat],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            try:
                result = await env.client.execute_workflow(
                    MonthlyClosingWorkflow.run,
                    id=f"billing-repeat-{uuid4()}",
                    task_queue=queue,
                )
            except WorkflowFailureError as exc:
                result = exc.cause
    return result, calls


@pytest.mark.integration
async def test_an_unread_organization_is_closed_by_a_repeat():
    result, calls = await _close(
        {"invoices_created": 5, "errors": 2, "retry_org_ids": ["org-1", "org-2"]},
        [
            {"invoices_created": 1, "errors": 1, "retry_org_ids": ["org-2"]},
            {"invoices_created": 1},
        ],
    )

    # Only the organizations that are left, for the month of the first run.
    assert calls == [
        ("2027-01", "", ["org-1", "org-2"]),
        ("2027-01", "", ["org-2"]),
    ]
    assert (result.invoices_created, result.errors) == (7, 0)
    assert result.retry_org_ids == []


@pytest.mark.integration
@pytest.mark.parametrize(
    ("retry_org_ids", "repeats"), [(["org-1"], len(REPEAT_AFTER)), ([], 0)]
)
async def test_the_run_fails_when_an_organization_is_left_over(retry_org_ids, repeats):
    """An error that a repeat could charge twice is left to staff at once."""
    result, calls = await _close(
        {"errors": 1, "retry_org_ids": retry_org_ids},
        [{"errors": 1, "retry_org_ids": retry_org_ids}],
    )

    assert isinstance(result, ApplicationError)
    assert "1 organization(s) have no finished invoice for 2027-01" in str(result)
    assert len(calls) == repeats


@pytest.mark.integration
async def test_a_run_without_errors_repeats_nothing():
    result, calls = await _close({"invoices_created": 5}, [])

    assert calls == []
    assert (result.invoices_created, result.status) == (5, "COMPLETED")


async def test_the_activity_closes_only_the_named_organizations(monkeypatch):
    asked = []

    def run_for_period(**kwargs):
        asked.append((kwargs["period"], kwargs["org_id"]))
        failed = kwargs["org_id"] == "org-2"
        return SimpleNamespace(
            created=0 if failed else 1,
            skipped=0,
            errors=1 if failed else 0,
            retry_org_ids=["org-2"] if failed else [],
        )

    module = ModuleType("ee.cloud.billing.invoice_generation")
    module.InvoiceGenerationService = SimpleNamespace(run_for_period=run_for_period)
    monkeypatch.setitem(sys.modules, module.__name__, module)

    result = await ActivityEnvironment().run(
        activities.generate_monthly_invoices_activity,
        MonthlyInvoiceInput(period="2027-01", org_ids=["org-1", "org-2"]),
    )

    assert asked == [("2027-01", "org-1"), ("2027-01", "org-2")]
    assert (result.invoices_created, result.errors) == (1, 1)
    assert result.retry_org_ids == ["org-2"]
