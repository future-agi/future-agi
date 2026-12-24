"""Regression tests for shared-row write and lock contention during grading."""

from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from model_hub.models.choices import StatusType
from model_hub.models.evals_metric import EvalTemplate
from simulate.models import (
    CallExecution,
    HostedHarnessJob,
    RunTest,
    Scenarios,
    SimulateEvalConfig,
    TestExecution,
)
from simulate.services import harness_usage
from simulate.services.evaluation_denials import record_evaluation_denial
from simulate.services.hosted_harness import create_hosted_job, register_attempt
from simulate.services.scoring_status import update_eval_config_status_if_changed
from simulate.tests.test_hosted_harness_channels import _payload
from tfc.utils.evaluation_denials import EvaluationRateLimited

pytestmark = pytest.mark.django_db


def _make_eval_config(organization, workspace, *, status: str) -> SimulateEvalConfig:
    template = EvalTemplate.no_workspace_objects.create(
        name="Contention eval template",
        organization=organization,
        workspace=workspace,
        config={"output": "float"},
    )
    run_test = RunTest.no_workspace_objects.create(
        name="Contention run test",
        organization=organization,
        workspace=workspace,
    )
    return SimulateEvalConfig.no_workspace_objects.create(
        name="Contention eval config",
        eval_template=template,
        run_test=run_test,
        status=status,
    )


def test_update_eval_config_status_skips_matching_in_memory_status(
    organization, workspace
):
    eval_config = _make_eval_config(
        organization, workspace, status=StatusType.COMPLETED.value
    )
    with CaptureQueriesContext(connection) as queries:
        changed = update_eval_config_status_if_changed(
            eval_config, StatusType.COMPLETED.value
        )
    assert changed is False
    assert len(queries) == 0


def test_update_eval_config_status_skips_stale_concurrent_writer(
    organization, workspace
):
    eval_config = _make_eval_config(
        organization, workspace, status=StatusType.QUEUED.value
    )
    stale_copy = SimulateEvalConfig.all_objects.get(pk=eval_config.pk)

    first_changed = update_eval_config_status_if_changed(
        eval_config, StatusType.COMPLETED.value
    )
    assert first_changed is True
    eval_config.refresh_from_db()
    assert eval_config.status == StatusType.COMPLETED.value
    updated_at_after_first = eval_config.updated_at

    # Stale copy still holds QUEUED in memory; conditional UPDATE must match 0 rows
    # and leave updated_at untouched.
    second_changed = update_eval_config_status_if_changed(
        stale_copy, StatusType.COMPLETED.value
    )
    assert second_changed is False
    assert stale_copy.status == StatusType.COMPLETED.value
    eval_config.refresh_from_db()
    assert eval_config.updated_at == updated_at_after_first


def test_record_evaluation_denial_skips_config_update_when_already_failed(
    organization, workspace
):
    eval_config = _make_eval_config(
        organization, workspace, status=StatusType.FAILED.value
    )
    execution = TestExecution.no_workspace_objects.create(
        run_test=eval_config.run_test, status="completed"
    )
    scenario = Scenarios.no_workspace_objects.create(
        name="Denial contention scenario",
        source="synthetic",
        organization=organization,
        workspace=workspace,
    )
    call = CallExecution.no_workspace_objects.create(
        test_execution=execution, scenario=scenario, status="completed"
    )
    updated_at_before = eval_config.updated_at

    with CaptureQueriesContext(connection) as queries:
        record_evaluation_denial(call, eval_config, EvaluationRateLimited())

    eval_config_updates = [
        q["sql"]
        for q in queries
        if "simulate_eval_config" in q["sql"] and "UPDATE" in q["sql"].upper()
    ]
    assert eval_config_updates == []
    eval_config.refresh_from_db()
    assert eval_config.status == StatusType.FAILED.value
    assert eval_config.updated_at == updated_at_before


def test_check_harness_usage_does_not_lock_job_during_receipt_scan(
    organization, monkeypatch
):
    job, _ = create_hosted_job(organization, _payload(), idempotency_key=str(uuid4()))
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")

    monkeypatch.setattr(
        harness_usage,
        "check_harness_action",
        lambda _org, _action: {"allowed": True},
    )
    monkeypatch.setattr(harness_usage, "is_cloud_billing_active", lambda: True)
    monkeypatch.setattr(harness_usage, "job_dollar_cap", lambda _job: Decimal("10"))
    monkeypatch.setattr(harness_usage, "credits_of", lambda usd: float(usd * 100))

    seen_for_update_during_scan = []

    def _scan_sim(_job):
        return Decimal("0.0100"), None

    def _scan_hold(_job):
        return Decimal("0.0000")

    monkeypatch.setattr(harness_usage, "provisional_sim_usd", _scan_sim)
    monkeypatch.setattr(harness_usage, "pending_eval_hold_usd", _scan_hold)

    with CaptureQueriesContext(connection) as allowed_queries:
        decision = harness_usage.check_harness_usage(capability.attempt, "text_call")

    assert decision["allowed"] is True
    assert not any("FOR UPDATE" in q["sql"].upper() for q in allowed_queries)

    # When the credit limit is reached, receipt scanning still finishes before
    # acquiring FOR UPDATE to persist usage_limit and limit_reached_at.
    with CaptureQueriesContext(connection) as blocked_queries:

        def _scan_over_cap(_job):
            seen_for_update_during_scan.extend(
                q["sql"] for q in blocked_queries if "FOR UPDATE" in q["sql"].upper()
            )
            return Decimal("0.2000"), None

        monkeypatch.setattr(harness_usage, "provisional_sim_usd", _scan_over_cap)
        blocked = harness_usage.check_harness_usage(capability.attempt, "text_call")

    assert blocked["allowed"] is False
    assert blocked["error_code"] == "RUN_CREDIT_LIMIT"
    assert seen_for_update_during_scan == []
    job.refresh_from_db()
    assert job.payload["metadata"]["usage_limit"]["error_code"] == "RUN_CREDIT_LIMIT"
    assert job.limit_reached_at is not None


def test_check_harness_usage_does_not_clobber_newer_limit_on_clear(
    organization, monkeypatch
):
    job, _ = create_hosted_job(organization, _payload(), idempotency_key=str(uuid4()))
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    stale_stamp = timezone.now()
    job.limit_reached_at = stale_stamp
    job.payload = {
        **job.payload,
        "metadata": {
            **(job.payload.get("metadata") or {}),
            "usage_limit": {"allowed": False, "error_code": "RUN_CREDIT_LIMIT"},
        },
    }
    job.save(update_fields=["payload", "limit_reached_at", "updated_at"])

    monkeypatch.setattr(
        harness_usage,
        "check_harness_action",
        lambda _org, _action: {"allowed": True},
    )
    monkeypatch.setattr(harness_usage, "is_cloud_billing_active", lambda: True)
    monkeypatch.setattr(harness_usage, "job_dollar_cap", lambda _job: Decimal("10"))
    monkeypatch.setattr(harness_usage, "credits_of", lambda usd: float(usd * 100))
    monkeypatch.setattr(
        harness_usage, "pending_eval_hold_usd", lambda _job: Decimal("0.0000")
    )

    newer_limit = {"allowed": False, "error_code": "BUDGET_PAUSED"}

    def _scan_with_concurrent_write(_job):
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            payload={
                **job.payload,
                "metadata": {
                    **(job.payload.get("metadata") or {}),
                    "usage_limit": newer_limit,
                },
            }
        )
        return Decimal("0.0100"), None

    monkeypatch.setattr(
        harness_usage, "provisional_sim_usd", _scan_with_concurrent_write
    )

    result = harness_usage.check_harness_usage(capability.attempt, "text_call")
    assert result["allowed"] is True
    job.refresh_from_db()
    assert job.payload["metadata"]["usage_limit"] == newer_limit
    assert job.limit_reached_at == stale_stamp


def test_check_native_run_usage_does_not_lock_execution_during_receipt_scan(
    organization, workspace, monkeypatch
):
    run_test = RunTest.no_workspace_objects.create(
        name="Native usage contention run",
        organization=organization,
        workspace=workspace,
    )
    uncapped = TestExecution.no_workspace_objects.create(
        run_test=run_test,
        status="running",
        execution_metadata={},
    )
    capped = TestExecution.no_workspace_objects.create(
        run_test=run_test,
        status="running",
        execution_metadata={
            harness_usage.NATIVE_RUN_BUDGET_KEY: {
                "max_credits": 10,
                "eval_cost_usd": "0.0100",
            }
        },
    )

    monkeypatch.setattr(harness_usage, "is_cloud_billing_active", lambda: True)
    monkeypatch.setattr(harness_usage, "credits_of", lambda usd: float(usd * 100))
    monkeypatch.setattr(
        harness_usage, "native_sim_usd", lambda _exec_id: (Decimal("0.0100"), None)
    )
    monkeypatch.setattr(
        harness_usage, "native_pending_eval_hold_usd", lambda _exec: Decimal("0.0000")
    )

    with CaptureQueriesContext(connection) as uncapped_queries:
        res_uncapped = harness_usage.check_native_run_usage(uncapped.id)
    assert res_uncapped["allowed"] is True
    assert not any("FOR UPDATE" in q["sql"].upper() for q in uncapped_queries)

    with CaptureQueriesContext(connection) as allowed_queries:
        res_allowed = harness_usage.check_native_run_usage(capped.id)
    assert res_allowed["allowed"] is True
    assert not any("FOR UPDATE" in q["sql"].upper() for q in allowed_queries)

    seen_for_update_during_scan = []
    with CaptureQueriesContext(connection) as blocked_queries:

        def _scan_over_cap(_exec_id):
            seen_for_update_during_scan.extend(
                q["sql"] for q in blocked_queries if "FOR UPDATE" in q["sql"].upper()
            )
            return Decimal("0.2000"), None

        monkeypatch.setattr(harness_usage, "native_sim_usd", _scan_over_cap)
        res_blocked = harness_usage.check_native_run_usage(capped.id)

    assert res_blocked["allowed"] is False
    assert res_blocked["error_code"] == "RUN_CREDIT_LIMIT"
    assert seen_for_update_during_scan == []
    capped.refresh_from_db()
    budget = capped.execution_metadata[harness_usage.NATIVE_RUN_BUDGET_KEY]
    assert budget["usage_limit"]["error_code"] == "RUN_CREDIT_LIMIT"
    assert budget["limit_reached_at"] is not None
