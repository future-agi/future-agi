"""Unit tests for clearing stale limit_reached_at when pending-eval holds drain."""

from __future__ import annotations

import uuid
from contextlib import nullcontext
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from django.utils import timezone

from simulate.services import harness_usage, hosted_harness_ingestion

pytestmark = pytest.mark.unit


def _make_hosted_job(*, max_credits: int = 100) -> SimpleNamespace:
    saved: list[list[str]] = []

    def _save(*, update_fields=None):
        saved.append(list(update_fields or []))

    return SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        max_credits=max_credits,
        credit_unit_migrated=True,
        fix_eval_cost_usd=Decimal("0.0000"),
        limit_reached_at=None,
        current_attempt_number=1,
        credentials_revoked_through=0,
        payload={"metadata": {}},
        cancel_requested_at=None,
        cancel_reason="",
        save=_save,
        saved_updates=saved,
    )


def _wire_hosted_usage(
    monkeypatch,
    job: SimpleNamespace,
    *,
    sim_usd_fn,
    hold_usd_fn,
) -> SimpleNamespace:
    job_qs = MagicMock()
    job_qs.get.return_value = job
    job_qs.select_for_update.return_value.get.return_value = job
    monkeypatch.setattr(
        harness_usage,
        "HostedHarnessJob",
        SimpleNamespace(no_workspace_objects=job_qs),
    )
    monkeypatch.setattr(harness_usage.transaction, "atomic", lambda: nullcontext())
    monkeypatch.setattr(harness_usage, "is_cloud_billing_active", lambda: True)
    monkeypatch.setattr(harness_usage, "job_dollar_cap", lambda j: j.max_credits)
    monkeypatch.setattr(
        harness_usage, "check_harness_action", lambda *_a, **_kw: {"allowed": True}
    )
    monkeypatch.setattr(
        harness_usage, "provisional_sim_usd", lambda _j: (sim_usd_fn(), {})
    )
    monkeypatch.setattr(
        harness_usage, "pending_eval_hold_usd", lambda _j: hold_usd_fn()
    )
    attempt = SimpleNamespace(
        id=uuid.uuid4(),
        attempt_number=1,
        state="running",
        expires_at=timezone.now() + timedelta(minutes=5),
        job=job,
        job_id=job.id,
    )
    attempt_qs = MagicMock()
    attempt_qs.using.return_value.select_related.return_value.get.return_value = attempt
    attempt_qs.select_for_update.return_value.select_related.return_value.get.return_value = attempt
    attempt_model = SimpleNamespace(
        no_workspace_objects=attempt_qs,
        State=harness_usage.HostedHarnessAttempt.State,
    )
    monkeypatch.setattr(harness_usage, "HostedHarnessAttempt", attempt_model)
    monkeypatch.setattr(hosted_harness_ingestion, "HostedHarnessAttempt", attempt_model)
    return attempt


def test_check_harness_usage_clears_limit_reached_at_when_eval_hold_drains(
    monkeypatch,
):
    job = _make_hosted_job(max_credits=100)
    hold = {"usd": Decimal("100.0000")}
    attempt = _wire_hosted_usage(
        monkeypatch,
        job,
        sim_usd_fn=lambda: Decimal("10.0000"),
        hold_usd_fn=lambda: hold["usd"],
    )

    denied = harness_usage.check_harness_usage(attempt, "text_call")
    assert denied["allowed"] is False
    assert denied["error_code"] == "RUN_CREDIT_LIMIT"
    assert job.limit_reached_at is not None
    assert job.payload["metadata"]["usage_limit"]["error_code"] == "RUN_CREDIT_LIMIT"

    # Once pending evals finish and the conservative hold drains, projected spend
    # drops below max_credits and stale limit_reached_at must be cleared.
    hold["usd"] = Decimal("0.0000")
    allowed = harness_usage.check_harness_usage(attempt, "text_call")
    assert allowed["allowed"] is True
    assert job.limit_reached_at is None
    assert "usage_limit" not in job.payload["metadata"]
    assert "limit_reached_at" in job.saved_updates[-1]


def test_check_harness_usage_keeps_limit_reached_at_when_actual_spend_at_cap(
    monkeypatch,
):
    job = _make_hosted_job(max_credits=50)
    attempt = _wire_hosted_usage(
        monkeypatch,
        job,
        sim_usd_fn=lambda: Decimal("50.0000"),
        hold_usd_fn=lambda: Decimal("0.0000"),
    )

    denied = harness_usage.check_harness_usage(attempt, "text_call")
    assert denied["allowed"] is False
    assert denied["error_code"] == "RUN_CREDIT_LIMIT"
    first_stamp = job.limit_reached_at
    assert first_stamp is not None

    denied_again = harness_usage.check_harness_usage(attempt, "text_call")
    assert denied_again["allowed"] is False
    assert job.limit_reached_at == first_stamp


def test_check_native_run_usage_clears_limit_reached_at_when_eval_hold_drains(
    monkeypatch,
):
    saved: list[list[str]] = []
    execution = SimpleNamespace(
        id=uuid.uuid4(),
        execution_metadata={
            harness_usage.NATIVE_RUN_BUDGET_KEY: {
                "max_credits": 100,
                "eval_cost_usd": "0.0000",
            }
        },
        save=lambda *, update_fields=None: saved.append(list(update_fields or [])),
    )
    exec_qs = MagicMock()
    exec_qs.filter.return_value.first.return_value = execution
    exec_qs.select_for_update.return_value.filter.return_value.first.return_value = (
        execution
    )
    monkeypatch.setattr(
        harness_usage,
        "TestExecution",
        SimpleNamespace(no_workspace_objects=exec_qs),
    )
    monkeypatch.setattr(harness_usage.transaction, "atomic", lambda: nullcontext())
    monkeypatch.setattr(harness_usage, "is_cloud_billing_active", lambda: True)

    hold = {"usd": Decimal("100.0000")}
    monkeypatch.setattr(
        harness_usage, "native_sim_usd", lambda _id: (Decimal("10.0000"), {})
    )
    monkeypatch.setattr(
        harness_usage, "native_pending_eval_hold_usd", lambda _ex: hold["usd"]
    )

    denied = harness_usage.check_native_run_usage(execution.id)
    assert denied["allowed"] is False
    assert denied["error_code"] == "RUN_CREDIT_LIMIT"
    budget = execution.execution_metadata[harness_usage.NATIVE_RUN_BUDGET_KEY]
    assert budget.get("limit_reached_at") is not None

    hold["usd"] = Decimal("0.0000")
    allowed = harness_usage.check_native_run_usage(execution.id)
    assert allowed["allowed"] is True
    budget = execution.execution_metadata[harness_usage.NATIVE_RUN_BUDGET_KEY]
    assert budget.get("limit_reached_at") is None
    assert "usage_limit" not in budget
    assert "execution_metadata" in saved[-1]


def test_sandbox_tick_cap_check_clears_stale_limit_reached_at_when_eval_hold_drains(
    monkeypatch,
):
    job = _make_hosted_job(max_credits=100)
    job.limit_reached_at = timezone.now()
    job.payload = {
        "metadata": {
            "usage_limit": {
                "allowed": False,
                "error_code": "RUN_CREDIT_LIMIT",
                "reason": "This run reached its limit of 100 credits.",
            }
        }
    }
    _wire_hosted_usage(
        monkeypatch,
        job,
        sim_usd_fn=lambda: Decimal("10.0000"),
        hold_usd_fn=lambda: Decimal("0.0000"),
    )

    exceeded = harness_usage._enforce_run_credit_cap_after_sandbox_tick(
        job.id, timezone.now()
    )
    assert exceeded is False
    assert job.limit_reached_at is None
    assert "usage_limit" not in job.payload["metadata"]
    assert "limit_reached_at" in job.saved_updates[-1]

    # Non-run-cap usage_limit entries (e.g. FREE_TIER_LIMIT) are preserved.
    job.limit_reached_at = timezone.now()
    job.payload = {
        "metadata": {
            "usage_limit": {
                "allowed": False,
                "error_code": "FREE_TIER_LIMIT",
            }
        }
    }
    exceeded_org = harness_usage._enforce_run_credit_cap_after_sandbox_tick(
        job.id, timezone.now()
    )
    assert exceeded_org is False
    assert job.limit_reached_at is None
    assert job.payload["metadata"]["usage_limit"]["error_code"] == "FREE_TIER_LIMIT"


@pytest.mark.parametrize("deleting", [False, True])
def test_sandbox_tick_stops_a_run_whose_spend_cannot_be_priced(monkeypatch, deleting):
    def unpriced():
        raise RuntimeError("billing database unavailable")

    job = _make_hosted_job(max_credits=100)
    _wire_hosted_usage(
        monkeypatch, job, sim_usd_fn=unpriced, hold_usd_fn=lambda: Decimal("0.0000")
    )
    canceled = []
    monkeypatch.setattr(
        harness_usage, "_cancel_sandbox_workflow_after_credit_cap", canceled.append
    )
    monkeypatch.setattr(
        harness_usage.transaction, "on_commit", lambda callback: callback()
    )

    stopped = harness_usage._enforce_run_credit_cap_after_sandbox_tick(
        job.id, timezone.now(), stop_if_unknown=not deleting
    )

    # A sandbox that is deleted next has nothing left to stop.
    assert stopped is not deleting
    assert canceled == ([] if deleting else [str(job.id)])
    assert (job.cancel_requested_at is None) is deleting
    # The customer's limit was not reached, and the run does not say that it was.
    assert job.limit_reached_at is None
    code = job.payload["metadata"].get("usage_limit", {}).get("error_code")
    assert code == (None if deleting else "usage_check_failed")
