"""Tests for the run cost read model and GET /simulate/v3/test-executions/{id}/cost/."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from django.test import override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import Organization, User, Workspace
from accounts.models.workspace import WorkspaceMembership
from simulate.constants.live_view import (
    LiveAgentConnector,
    RunCostNotInTotalStatus,
    RunCostState,
)
from simulate.models import (
    CallExecution,
    HostedHarnessAttempt,
    HostedHarnessCleanupReceipt,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    RunTest,
    Scenarios,
    TestExecution,
)
from simulate.selectors.run_cost import (
    _ActionAccumulator,
    _reconcile_actions,
    get_run_cost,
)
from simulate.serializers.live_view import RunCostResponseSerializer


def _cost_url(execution_id: uuid.UUID) -> str:
    return f"/simulate/v3/test-executions/{execution_id}/cost/"


def _create_hosted_run(
    organization: Organization,
    workspace: Workspace,
    *,
    connector: str = LiveAgentConnector.GITHUB.value,
    source_kind: str = "github",
    job_state: str = HostedHarnessJob.State.RUNNING,
    execution_status: str = TestExecution.ExecutionStatus.RUNNING,
    simulation_only: bool = True,
    metadata_extra: dict | None = None,
    with_attempt: bool = True,
) -> tuple[TestExecution, HostedHarnessJob, HostedHarnessAttempt | None]:
    run_test = RunTest.no_workspace_objects.create(
        name=f"Cost run {uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
    )
    execution = TestExecution.no_workspace_objects.create(
        run_test=run_test,
        status=execution_status,
        total_scenarios=2,
        total_calls=2,
    )
    source: dict = {"kind": source_kind}
    if source_kind == "remote":
        source["endpoint"] = "https://agent.customer.example/chat"
    payload = {
        "source": source,
        "agent": {"connector": connector},
        "metadata": {
            "simulation_only": simulation_only,
            **(metadata_extra or {}),
        },
    }
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=f"cost-test-{uuid.uuid4()}",
        request_digest="sha256:" + "a" * 64,
        schema_version="futureagi.hosted-harness.v1",
        payload=payload,
        state=job_state,
        current_stage=job_state,
        current_attempt_number=1 if with_attempt else 0,
        seed=42,
        scenario_count=2,
        artifact_level="full",
        max_artifact_bytes=10 * 1024 * 1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        run_test=run_test,
        test_execution=execution,
    )
    attempt = None
    if with_attempt:
        attempt = HostedHarnessAttempt.no_workspace_objects.create(
            job=job,
            attempt_number=1,
            token_hash="1" * 64,
            fence_hash="2" * 64,
            expires_at=timezone.now() + timedelta(hours=1),
            state=(
                HostedHarnessAttempt.State.COMPLETED
                if job_state == HostedHarnessJob.State.COMPLETED
                else HostedHarnessAttempt.State.RUNNING
            ),
        )
    return execution, job, attempt


def _add_trial(
    execution: TestExecution,
    job: HostedHarnessJob,
    attempt: HostedHarnessAttempt,
    *,
    scenario_key: str,
    receipt_status: str = "passed",
    failure_domain: str | None = None,
    failure_code: str | None = None,
    call_started: bool = True,
    call_status: str = CallExecution.CallStatus.COMPLETED,
    customer_cost_cents: int | None = None,
    target_cost_cents: int | None = None,
) -> tuple[HostedHarnessExecution, CallExecution, HostedHarnessReceipt]:
    sim_scenario = Scenarios.no_workspace_objects.create(
        name=f"Scenario {scenario_key}",
        source="{}",
        organization=job.organization,
        workspace=job.workspace,
    )
    call = CallExecution.no_workspace_objects.create(
        test_execution=execution,
        scenario=sim_scenario,
        status=call_status,
        duration_seconds=90 if call_started else 0,
        customer_cost_cents=customer_cost_cents,
    )
    scenario, _ = HostedHarnessScenario.no_workspace_objects.get_or_create(
        job=job,
        scenario_key=scenario_key,
        defaults={
            "name": f"Scenario {scenario_key}",
            "instruction": "Help the caller",
            "call_execution": call,
        },
    )
    harness_execution = HostedHarnessExecution.no_workspace_objects.create(
        job=job,
        source_scenario=scenario,
        execution_key=f"{scenario_key}__t1",
        trial_index=1,
        call_execution=call,
    )
    call_body: dict[str, Any] | None = None
    if call_started:
        call_body = {"duration_ms": 90_000, "turns": 6}
        if target_cost_cents is not None:
            call_body["target_metrics"] = {"cost_cents": target_cost_cents}
    failure = (
        {"domain": failure_domain, "code": failure_code or "failed"}
        if failure_domain
        else None
    )
    receipt = HostedHarnessReceipt.no_workspace_objects.create(
        job=job,
        attempt=attempt,
        scenario=scenario,
        execution=harness_execution,
        attempt_number=attempt.attempt_number,
        digest="sha256:" + "b" * 64,
        status=receipt_status,
        body={"call": call_body, "failure": failure},
    )
    return harness_execution, call, receipt


def _usage_record(
    *,
    action: str,
    execution_key: str,
    amount: float,
    occurred_at: datetime | None = None,
    funding: str = "platform",
    outcome: str = "completed",
    failure_domain: str | None = None,
    record_id: str | None = None,
) -> dict:
    item = {
        "id": record_id or str(uuid.uuid4()),
        "action": action,
        "scenario_key": execution_key,
        "amount": amount,
        "funding": funding,
        "occurred_at": (occurred_at or timezone.now()).isoformat(),
        "outcome": outcome,
    }
    if failure_domain is not None:
        item["failure_domain"] = failure_domain
    return item


def _seed_pricing(
    *,
    organization: Organization | None = None,
    voice_usd_per_min: str = "0.08",
    text_usd_per_token: str = "0.000002",
) -> None:
    from ee.usage.models.usage import PlanPricing

    PlanPricing.no_workspace_objects.filter(
        dimension__in=("voice_sim_minutes", "text_sim_tokens"),
        organization=organization,
    ).delete()
    PlanPricing.no_workspace_objects.create(
        dimension="voice_sim_minutes",
        tier_start=Decimal("0"),
        tier_end=None,
        price_per_unit=Decimal(voice_usd_per_min),
        display_unit="minutes",
        organization=organization,
    )
    PlanPricing.no_workspace_objects.create(
        dimension="text_sim_tokens",
        tier_start=Decimal("0"),
        tier_end=None,
        price_per_unit=Decimal(text_usd_per_token),
        display_unit="tokens",
        organization=organization,
    )


def _assert_contract_and_invariants(payload: dict) -> None:
    serializer = RunCostResponseSerializer(data=payload)
    assert serializer.is_valid(), serializer.errors
    assert set(payload.keys()) == {
        "credits_total",
        "state",
        "final_reason",
        "by_action",
        "not_in_total",
        "history",
    }
    credits_sum = sum(
        (Decimal(str(row["credits"])) for row in payload["by_action"]),
        Decimal("0"),
    )
    assert credits_sum == Decimal(str(payload["credits_total"]))
    assert sum(row["credits"] for row in payload["by_action"]) == pytest.approx(
        payload["credits_total"]
    )
    if payload["credits_total"] > 0:
        share_sum = sum(
            (Decimal(str(row["share"])) for row in payload["by_action"]),
            Decimal("0"),
        )
        assert share_sum == Decimal("1.0000")
        assert all(0.0 <= row["share"] <= 1.0 for row in payload["by_action"])
    else:
        assert all(row["share"] == 0.0 for row in payload["by_action"])
    timestamps = [row["at"] for row in payload["history"]]
    assert timestamps == sorted(timestamps)


def test_reconcile_actions_handles_repeating_fractions_and_tiny_rounding_overflow():
    equal_thirds = [
        _ActionAccumulator(
            action=f"action_{idx}",
            unit="trials",
            quantity=Decimal("3"),
            credits=Decimal("1") / Decimal("3"),
        )
        for idx in range(3)
    ]
    total, rows = _reconcile_actions(equal_thirds)
    assert total == Decimal("1.0000")
    assert sum(Decimal(str(row["credits"])) for row in rows) == total
    assert sum(Decimal(str(row["share"])) for row in rows) == Decimal("1.0000")

    # Five rows of 0.00006 sum to 0.0003, while individual rounding gives 5 x 0.0001 = 0.0005.
    tiny_overflow = [
        _ActionAccumulator(
            action=f"tiny_{idx}",
            unit="events",
            quantity=Decimal("1"),
            credits=Decimal("0.00006"),
        )
        for idx in range(5)
    ]
    tiny_total, tiny_rows = _reconcile_actions(tiny_overflow)
    assert tiny_total == Decimal("0.0003")
    assert sum(Decimal(str(row["credits"])) for row in tiny_rows) == tiny_total
    assert all(row["credits"] >= 0.0 for row in tiny_rows)
    assert sum(Decimal(str(row["share"])) for row in tiny_rows) == Decimal("1.0000")


@pytest.mark.django_db
def test_provisional_while_running_and_unsealed_then_flips_final_on_seal(
    auth_client, organization, workspace
):
    _seed_pricing(voice_usd_per_min="0.025")  # 2.5 credits / minute
    execution, job, attempt = _create_hosted_run(
        organization,
        workspace,
        connector=LiveAgentConnector.GITHUB.value,
        source_kind="github",
        job_state=HostedHarnessJob.State.RUNNING,
        execution_status=TestExecution.ExecutionStatus.RUNNING,
    )
    assert attempt is not None
    t0 = datetime(2026, 12, 4, 10, 0, 0, tzinfo=UTC)
    exec_one, _, _ = _add_trial(execution, job, attempt, scenario_key="refund")
    attempt.usage_report = {
        "schema_version": "futureagi.harness-usage.v1",
        "records": [
            _usage_record(
                action="voice_call",
                execution_key=exec_one.execution_key,
                amount=4.0,
                occurred_at=t0,
            )
        ],
    }
    attempt.sandbox_runtime = {"seconds": 120.0}
    attempt.save(update_fields=["usage_report", "sandbox_runtime", "updated_at"])

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        running_resp = auth_client.get(_cost_url(execution.id))
        assert running_resp.status_code == status.HTTP_200_OK
        running_data = running_resp.json()
        _assert_contract_and_invariants(running_data)
        assert running_data["state"] == RunCostState.PROVISIONAL.value
        assert running_data["credits_total"] == 10.0
        assert running_data["by_action"] == [
            {
                "action": "voice_call",
                "quantity": 4.0,
                "unit": "minutes",
                "rate": 2.5,
                "credits": 10.0,
                "share": 1.0,
            }
        ]
        assert any(
            row["status"] == RunCostNotInTotalStatus.NOT_CHARGED.value
            and "Hosted sandbox runtime" in row["item"]
            and row["amount"] == 0.0
            for row in running_data["not_in_total"]
        )

        # Complete job & execution with verified cleanup, but NO usage_sealed_at yet -> still provisional.
        job.state = HostedHarnessJob.State.COMPLETED
        job.save(update_fields=["state", "updated_at"])
        execution.status = TestExecution.ExecutionStatus.COMPLETED
        execution.save(update_fields=["status", "updated_at"])
        cleanup = HostedHarnessCleanupReceipt.no_workspace_objects.create(
            attempt=attempt,
            provider_ref="sbx-1",
            verified_absent=True,
            details={},
        )
        unsealed_resp = auth_client.get(_cost_url(execution.id))
        assert unsealed_resp.status_code == status.HTTP_200_OK
        unsealed_data = unsealed_resp.json()
        _assert_contract_and_invariants(unsealed_data)
        assert unsealed_data["state"] == RunCostState.PROVISIONAL.value
        assert "usage seal" in unsealed_data["final_reason"].lower()

        # Seal usage -> flips to final.
        sealed_at = (t0 + timedelta(minutes=5)).isoformat()
        cleanup.details = {"usage_sealed_at": sealed_at}
        cleanup.save(update_fields=["details", "updated_at"])

        final_resp = auth_client.get(_cost_url(execution.id))
        assert final_resp.status_code == status.HTTP_200_OK
        final_data = final_resp.json()
        _assert_contract_and_invariants(final_data)
        assert final_data["state"] == RunCostState.FINAL.value
        assert "sealed" in final_data["final_reason"].lower()
        assert any(row["event"] == "Usage sealed" for row in final_data["history"])


@pytest.mark.django_db
def test_stays_provisional_while_evaluating_or_while_second_attempt_is_unsealed(
    organization, workspace
):
    execution, job, attempt_one = _create_hosted_run(
        organization,
        workspace,
        job_state=HostedHarnessJob.State.COMPLETED,
        execution_status=TestExecution.ExecutionStatus.EVALUATING,
    )
    assert attempt_one is not None
    HostedHarnessCleanupReceipt.no_workspace_objects.create(
        attempt=attempt_one,
        provider_ref="sbx-1",
        verified_absent=True,
        details={"usage_sealed_at": timezone.now().isoformat()},
    )

    evaluating_cost = get_run_cost(execution)
    assert evaluating_cost["state"] == RunCostState.PROVISIONAL.value
    assert "evaluation" in (evaluating_cost["final_reason"] or "").lower()

    # Execution settles, but a resumed second attempt is not yet sealed -> still provisional.
    execution.status = TestExecution.ExecutionStatus.COMPLETED
    execution.save(update_fields=["status", "updated_at"])
    attempt_two = HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=2,
        token_hash="3" * 64,
        fence_hash="4" * 64,
        expires_at=timezone.now() + timedelta(hours=1),
        state=HostedHarnessAttempt.State.COMPLETED,
    )
    second_cleanup = HostedHarnessCleanupReceipt.no_workspace_objects.create(
        attempt=attempt_two,
        provider_ref="sbx-2",
        verified_absent=True,
        details={},
    )
    assert get_run_cost(execution)["state"] == RunCostState.PROVISIONAL.value

    second_cleanup.details = {"usage_sealed_at": timezone.now().isoformat()}
    second_cleanup.save(update_fields=["details", "updated_at"])
    assert get_run_cost(execution)["state"] == RunCostState.FINAL.value


@pytest.mark.django_db
def test_provider_usage_pending_blocks_final_until_reported_and_populates_not_in_total(
    auth_client, organization, workspace
):
    _seed_pricing(voice_usd_per_min="0.05")  # 5 credits / min
    execution, job, attempt = _create_hosted_run(
        organization,
        workspace,
        connector=LiveAgentConnector.VAPI.value,
        source_kind="provider",
        job_state=HostedHarnessJob.State.COMPLETED,
        execution_status=TestExecution.ExecutionStatus.COMPLETED,
    )
    assert attempt is not None
    exec_one, call_one, _ = _add_trial(
        execution, job, attempt, scenario_key="vapi-one", customer_cost_cents=None
    )
    exec_two, call_two, _ = _add_trial(
        execution, job, attempt, scenario_key="vapi-two", customer_cost_cents=75
    )
    attempt.usage_report = {
        "schema_version": "futureagi.harness-usage.v1",
        "records": [
            _usage_record(
                action="voice_call",
                execution_key=exec_one.execution_key,
                amount=1.5,
            ),
            _usage_record(
                action="voice_call",
                execution_key=exec_two.execution_key,
                amount=1.5,
            ),
        ],
    }
    attempt.save(update_fields=["usage_report", "updated_at"])
    HostedHarnessCleanupReceipt.no_workspace_objects.create(
        attempt=attempt,
        provider_ref="sbx-vapi",
        verified_absent=True,
        details={"usage_sealed_at": timezone.now().isoformat()},
    )

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        # One call still missing customer_cost_cents -> provisional + pending provider item.
        pending_resp = auth_client.get(_cost_url(execution.id))
        assert pending_resp.status_code == status.HTTP_200_OK
        pending_data = pending_resp.json()
        _assert_contract_and_invariants(pending_data)
        assert pending_data["state"] == RunCostState.PROVISIONAL.value
        assert "Vapi" in pending_data["final_reason"]
        assert pending_data["credits_total"] == 15.0
        vapi_row = next(
            row for row in pending_data["not_in_total"] if "Vapi" in row["item"]
        )
        assert vapi_row["status"] == RunCostNotInTotalStatus.PENDING.value
        assert vapi_row["amount"] == 0.75
        assert vapi_row["currency"] == "USD"

        # Once Vapi reports cost for call_one too -> flips to final + billed_by_provider.
        call_one.customer_cost_cents = 50
        call_one.save(update_fields=["customer_cost_cents", "updated_at"])

        settled_resp = auth_client.get(_cost_url(execution.id))
        assert settled_resp.status_code == status.HTTP_200_OK
        settled_data = settled_resp.json()
        _assert_contract_and_invariants(settled_data)
        assert settled_data["state"] == RunCostState.FINAL.value
        assert "Vapi" in settled_data["final_reason"]
        vapi_settled = next(
            row for row in settled_data["not_in_total"] if "Vapi" in row["item"]
        )
        assert (
            vapi_settled["status"] == RunCostNotInTotalStatus.BILLED_BY_PROVIDER.value
        )
        assert vapi_settled["amount"] == 1.25
        assert vapi_settled["currency"] == "USD"


@pytest.mark.django_db
def test_customer_hosted_remote_and_mcp_populate_not_in_total(organization, workspace):
    for connector, source_kind, expected_text in (
        (LiveAgentConnector.REMOTE.value, "remote", "Customer-hosted agent endpoint"),
        (LiveAgentConnector.MCP_CLIENT.value, "remote", "Customer-hosted MCP server"),
    ):
        execution, job, attempt = _create_hosted_run(
            organization,
            workspace,
            connector=connector,
            source_kind=source_kind,
            job_state=HostedHarnessJob.State.COMPLETED,
            execution_status=TestExecution.ExecutionStatus.COMPLETED,
        )
        assert attempt is not None
        HostedHarnessCleanupReceipt.no_workspace_objects.create(
            attempt=attempt,
            provider_ref="sbx-remote",
            verified_absent=True,
            details={"usage_sealed_at": timezone.now().isoformat()},
        )
        data = RunCostResponseSerializer(get_run_cost(execution)).data
        _assert_contract_and_invariants(data)
        assert data["state"] == RunCostState.FINAL.value
        assert any(
            row["item"] == expected_text
            and row["status"] == RunCostNotInTotalStatus.CUSTOMER_HOSTED.value
            and row["amount"] is None
            and row["currency"] is None
            for row in data["not_in_total"]
        )


@pytest.mark.django_db
def test_infra_and_connectivity_failures_are_excluded_from_billing_and_listed_in_not_in_total(
    auth_client, organization, workspace
):
    _seed_pricing(voice_usd_per_min="0.10")  # 10 credits / min
    execution, job, attempt = _create_hosted_run(
        organization,
        workspace,
        connector=LiveAgentConnector.RETELL.value,
        source_kind="provider",
        job_state=HostedHarnessJob.State.COMPLETED,
        execution_status=TestExecution.ExecutionStatus.COMPLETED,
    )
    assert attempt is not None
    # One billable trial + two platform-failed trials (infrastructure + provider_rate_limited connectivity).
    exec_ok, _, _ = _add_trial(
        execution, job, attempt, scenario_key="ok-trial", customer_cost_cents=40
    )
    exec_infra, _, _ = _add_trial(
        execution,
        job,
        attempt,
        scenario_key="infra-trial",
        receipt_status="errored",
        failure_domain="infrastructure",
        failure_code="sandbox_disappeared",
        customer_cost_cents=None,
    )
    exec_429, _, _ = _add_trial(
        execution,
        job,
        attempt,
        scenario_key="rate-limited-trial",
        receipt_status="errored",
        failure_domain="connectivity",
        failure_code="provider_rate_limited",
        customer_cost_cents=None,
    )
    attempt.usage_report = {
        "schema_version": "futureagi.harness-usage.v1",
        "records": [
            _usage_record(
                action="voice_call", execution_key=exec_ok.execution_key, amount=2.0
            ),
            _usage_record(
                action="voice_call",
                execution_key=exec_infra.execution_key,
                amount=5.0,
                outcome="failed",
                failure_domain="infrastructure",
            ),
            _usage_record(
                action="voice_call",
                execution_key=exec_429.execution_key,
                amount=3.0,
                outcome="failed",
                failure_domain="connectivity",
            ),
        ],
    }
    attempt.save(update_fields=["usage_report", "updated_at"])
    HostedHarnessCleanupReceipt.no_workspace_objects.create(
        attempt=attempt,
        provider_ref="sbx-retell",
        verified_absent=True,
        details={"usage_sealed_at": timezone.now().isoformat()},
    )

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        response = auth_client.get(_cost_url(execution.id))
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        _assert_contract_and_invariants(data)
        # Only the 2.0 min billable trial is charged (20.0 credits); infra/429 trials are NOT billed.
        assert data["credits_total"] == 20.0
        assert len(data["by_action"]) == 1
        assert data["by_action"][0]["quantity"] == 2.0
        # Excluded infra trials do not block Retell finalization.
        assert data["state"] == RunCostState.FINAL.value
        assert any(
            row["status"] == RunCostNotInTotalStatus.NOT_CHARGED.value
            and "2 trials excluded due to infrastructure failure" == row["item"]
            and row["amount"] == 0.0
            for row in data["not_in_total"]
        )
        assert any(
            "excluded (infrastructure failure)" in row["event"]
            and row["credits"] == 0.0
            for row in data["history"]
        )


@pytest.mark.django_db
def test_ledger_entries_deduplicate_attempt_usage_and_merge_grading_and_analysis(
    auth_client, organization, workspace
):
    from ee.usage.models.usage import UsageEventLog

    _seed_pricing(voice_usd_per_min="0.08", text_usd_per_token="0.000002")
    # Org-specific override: 10 credits/min (zsh.10/min) beats default zsh.08/min.
    _seed_pricing(
        organization=organization,
        voice_usd_per_min="0.10",
        text_usd_per_token="0.000002",
    )
    execution, job, attempt = _create_hosted_run(
        organization,
        workspace,
        job_state=HostedHarnessJob.State.COMPLETED,
        execution_status=TestExecution.ExecutionStatus.COMPLETED,
    )
    assert attempt is not None
    exec_one, _, _ = _add_trial(execution, job, attempt, scenario_key="ledger-trial")
    record_id = str(uuid.uuid4())
    t1 = datetime(2026, 12, 4, 11, 0, 0, tzinfo=UTC)
    attempt.usage_report = {
        "schema_version": "futureagi.harness-usage.v1",
        "records": [
            _usage_record(
                action="voice_call",
                execution_key=exec_one.execution_key,
                amount=3.0,
                occurred_at=t1,
                record_id=record_id,
            )
        ],
    }
    attempt.save(update_fields=["usage_report", "updated_at"])

    # Same deterministic event_id already persisted in UsageEventLog -> must NOT double-count!
    voice_event_id = uuid.uuid5(uuid.UUID(str(attempt.id)), record_id)
    UsageEventLog.objects.create(
        event_id=voice_event_id,
        organization=organization,
        workspace=workspace,
        event_type="voice_call",
        dimension="voice_sim_minutes",
        amount_raw=Decimal("3"),
        amount_display=Decimal("3"),
        period="2026-12",
        timestamp=t1,
        properties={
            "test_execution_id": str(execution.id),
            "harness_job_id": str(job.id),
        },
        status="success",
        cost_estimate=Decimal("0.3000"),  # 30 credits
    )
    # Grading + failure analysis ledger rows + one denied/rate-limited row (must be ignored).
    UsageEventLog.objects.create(
        event_id=uuid.uuid4(),
        organization=organization,
        workspace=workspace,
        event_type="jev_evaluator",
        dimension="ai_credits",
        amount_raw=Decimal("1.5"),
        amount_display=Decimal("1.5"),
        period="2026-12",
        timestamp=t1 + timedelta(minutes=1),
        properties={"source_id": str(execution.id)},
        status="success",
    )
    UsageEventLog.objects.create(
        event_id=uuid.uuid4(),
        organization=organization,
        workspace=workspace,
        event_type="turing_small_evaluator",
        dimension="ai_credits",
        amount_raw=Decimal("0.5"),
        amount_display=Decimal("0.5"),
        period="2026-12",
        timestamp=t1 + timedelta(minutes=2),
        properties={"test_execution_id": str(execution.id)},
        status="success",
    )
    UsageEventLog.objects.create(
        event_id=uuid.uuid4(),
        organization=organization,
        workspace=workspace,
        event_type="trace_error_analysis",
        dimension="ai_credits",
        amount_raw=Decimal("3.0"),
        amount_display=Decimal("3.0"),
        period="2026-12",
        timestamp=t1 + timedelta(minutes=3),
        properties={"source_id": str(execution.id)},
        status="success",
    )
    UsageEventLog.objects.create(
        event_id=uuid.uuid4(),
        organization=organization,
        workspace=workspace,
        event_type="jev_evaluator",
        dimension="ai_credits",
        amount_raw=Decimal("99.0"),
        amount_display=Decimal("99.0"),
        period="2026-12",
        timestamp=t1 + timedelta(minutes=4),
        properties={"source_id": str(execution.id)},
        status="quota_exceeded",
    )
    HostedHarnessCleanupReceipt.no_workspace_objects.create(
        attempt=attempt,
        provider_ref="sbx-ledger",
        verified_absent=True,
        details={"usage_sealed_at": (t1 + timedelta(minutes=5)).isoformat()},
    )

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        response = auth_client.get(_cost_url(execution.id))
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        _assert_contract_and_invariants(data)
        assert data["state"] == RunCostState.FINAL.value
        assert data["credits_total"] == 35.0
        by_action = {row["action"]: row for row in data["by_action"]}
        assert set(by_action.keys()) == {"voice_call", "failure_analysis", "grading"}
        assert by_action["voice_call"]["credits"] == 30.0
        assert by_action["failure_analysis"]["credits"] == 3.0
        assert by_action["grading"]["credits"] == 2.0
        assert by_action["grading"]["quantity"] == 2.0


@pytest.mark.django_db
def test_zero_usage_queued_run_and_zero_attempt_failed_run(organization, workspace):
    queued_exec, _, _ = _create_hosted_run(
        organization,
        workspace,
        job_state=HostedHarnessJob.State.QUEUED,
        execution_status=TestExecution.ExecutionStatus.PENDING,
        with_attempt=False,
    )
    queued_data = RunCostResponseSerializer(get_run_cost(queued_exec)).data
    _assert_contract_and_invariants(queued_data)
    assert queued_data["credits_total"] == 0.0
    assert queued_data["by_action"] == []
    assert queued_data["state"] == RunCostState.PROVISIONAL.value

    failed_exec, _, _ = _create_hosted_run(
        organization,
        workspace,
        job_state=HostedHarnessJob.State.FAILED,
        execution_status=TestExecution.ExecutionStatus.FAILED,
        with_attempt=False,
    )
    failed_data = RunCostResponseSerializer(get_run_cost(failed_exec)).data
    _assert_contract_and_invariants(failed_data)
    assert failed_data["credits_total"] == 0.0
    assert failed_data["state"] == RunCostState.FINAL.value


@pytest.mark.django_db
def test_classic_non_harness_execution_reads_from_ledger_and_calls(
    organization, workspace
):
    from ee.usage.models.usage import UsageEventLog

    run_test = RunTest.no_workspace_objects.create(
        name="Classic run",
        organization=organization,
        workspace=workspace,
    )
    execution = TestExecution.no_workspace_objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
    )
    sim_scenario = Scenarios.no_workspace_objects.create(
        name="Classic scenario",
        source="{}",
        organization=organization,
        workspace=workspace,
    )
    call = CallExecution.no_workspace_objects.create(
        test_execution=execution,
        scenario=sim_scenario,
        status=CallExecution.CallStatus.COMPLETED,
        duration_seconds=60,
        customer_cost_cents=18,
        provider_call_data={"vapi": {"id": "call_123"}},
    )
    UsageEventLog.objects.create(
        event_id=uuid.uuid4(),
        organization=organization,
        workspace=workspace,
        event_type="voice_call",
        dimension="voice_sim_minutes",
        amount_raw=Decimal("1"),
        amount_display=Decimal("1"),
        period="2026-12",
        timestamp=timezone.now(),
        properties={"source": "simulate", "source_id": str(call.id)},
        status="success",
        cost_estimate=Decimal("0.0800"),
    )

    data = RunCostResponseSerializer(get_run_cost(execution)).data
    _assert_contract_and_invariants(data)
    assert data["state"] == RunCostState.FINAL.value
    assert data["credits_total"] == 8.0
    assert any(
        row["status"] == RunCostNotInTotalStatus.BILLED_BY_PROVIDER.value
        and row["amount"] == 0.18
        for row in data["not_in_total"]
    )


@pytest.mark.django_db
def test_oss_mode_without_ee_usage_serves_valid_cost_response(
    auth_client, organization, workspace
):
    execution, job, attempt = _create_hosted_run(
        organization,
        workspace,
        job_state=HostedHarnessJob.State.COMPLETED,
        execution_status=TestExecution.ExecutionStatus.COMPLETED,
    )
    assert attempt is not None
    exec_one, _, _ = _add_trial(execution, job, attempt, scenario_key="oss-trial")
    attempt.usage_report = {
        "schema_version": "futureagi.harness-usage.v1",
        "records": [
            _usage_record(
                action="text_call", execution_key=exec_one.execution_key, amount=5000
            )
        ],
    }
    attempt.save(update_fields=["usage_report", "updated_at"])
    HostedHarnessCleanupReceipt.no_workspace_objects.create(
        attempt=attempt,
        provider_ref="sbx-oss",
        verified_absent=True,
        details={"usage_sealed_at": timezone.now().isoformat()},
    )

    with (
        override_settings(SIMULATE_LIVE_VIEW_ENABLED=True),
        patch.dict(
            "sys.modules",
            {"ee.usage.models.usage": None, "ee.usage.services.config": None},
        ),
    ):
        response = auth_client.get(_cost_url(execution.id))
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        _assert_contract_and_invariants(data)
        assert data["state"] == RunCostState.FINAL.value
        assert data["credits_total"] == 0.0
        assert data["by_action"][0]["action"] == "text_call"
        assert data["by_action"][0]["quantity"] == 5000.0
        assert data["by_action"][0]["rate"] == 0.0


@pytest.mark.django_db
def test_cost_endpoint_enforces_flag_auth_viewer_and_org_workspace_isolation(
    auth_client, organization, workspace, user
):
    from accounts.tests.test_rbac_regressions import _viewer_client

    execution, _, _ = _create_hosted_run(
        organization,
        workspace,
        job_state=HostedHarnessJob.State.RUNNING,
        execution_status=TestExecution.ExecutionStatus.RUNNING,
    )

    # Feature flag off -> 404 live_view_disabled.
    with override_settings(
        SIMULATE_LIVE_VIEW_ENABLED=False,
        SIMULATE_LIVE_VIEW_ORG_IDS=frozenset(),
    ):
        disabled = auth_client.get(_cost_url(execution.id))
        assert disabled.status_code == status.HTTP_404_NOT_FOUND
        assert disabled.json()["code"] == "live_view_disabled"

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        # Unauthenticated -> 401.
        anon = APIClient().get(_cost_url(execution.id))
        assert anon.status_code == status.HTTP_401_UNAUTHORIZED

        # Viewer in same org & workspace -> 200 OK.
        viewer = _viewer_client(organization, workspace)
        viewer_resp = viewer.get(_cost_url(execution.id))
        assert viewer_resp.status_code == status.HTTP_200_OK
        _assert_contract_and_invariants(viewer_resp.json())

        # Different non-default workspace in same organization -> 404.
        other_workspace = Workspace.no_workspace_objects.create(
            name="Isolated workspace",
            organization=organization,
            is_default=False,
            created_by=user,
        )
        WorkspaceMembership.objects.create(
            user=user,
            workspace=other_workspace,
            role="admin",
        )
        # Caller active in other_workspace cannot read run in default workspace.
        auth_client.set_workspace(other_workspace)
        try:
            wrong_ws = auth_client.get(_cost_url(execution.id))
            assert wrong_ws.status_code == status.HTTP_404_NOT_FOUND
        finally:
            auth_client.set_workspace(workspace)

        # Run in other_workspace cannot be read from default workspace.
        other_ws_execution, _, _ = _create_hosted_run(
            organization,
            other_workspace,
            job_state=HostedHarnessJob.State.RUNNING,
            execution_status=TestExecution.ExecutionStatus.RUNNING,
        )
        hidden_ws = auth_client.get(_cost_url(other_ws_execution.id))
        assert hidden_ws.status_code == status.HTTP_404_NOT_FOUND

        # Different organization -> 404.
        other_org = Organization.objects.create(name="Other Org Cost")
        other_user = User.objects.create_user(
            email=f"other-{uuid.uuid4().hex[:6]}@example.com",
            password="pass123456",
            organization=other_org,
        )
        other_org_ws = Workspace.no_workspace_objects.create(
            name="Default",
            organization=other_org,
            is_default=True,
            created_by=other_user,
        )
        WorkspaceMembership.objects.create(
            user=other_user,
            workspace=other_org_ws,
            role="admin",
        )
        other_client = APIClient()
        other_client.force_authenticate(user=other_user)
        wrong_org = other_client.get(
            _cost_url(execution.id),
            HTTP_X_WORKSPACE_ID=str(other_org_ws.id),
        )
        assert wrong_org.status_code == status.HTTP_404_NOT_FOUND

        # Unknown execution ID -> 404.
        missing = auth_client.get(_cost_url(uuid.uuid4()))
        assert missing.status_code == status.HTTP_404_NOT_FOUND

        # Soft-deleted TestExecution -> 404.
        execution.deleted = True
        execution.save(update_fields=["deleted", "updated_at"])
        deleted_resp = auth_client.get(_cost_url(execution.id))
        assert deleted_resp.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
def test_get_run_cost_executes_bounded_constant_queries_without_n_plus_one(
    organization, workspace
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    _seed_pricing(voice_usd_per_min="0.05")

    def _run_with_trials(trial_count: int) -> int:
        execution, job, attempt = _create_hosted_run(
            organization,
            workspace,
            connector=LiveAgentConnector.VAPI.value,
            source_kind="provider",
            job_state=HostedHarnessJob.State.COMPLETED,
            execution_status=TestExecution.ExecutionStatus.COMPLETED,
        )
        assert attempt is not None
        records = []
        for idx in range(trial_count):
            harness_exec, _, _ = _add_trial(
                execution,
                job,
                attempt,
                scenario_key=f"scale-{idx}",
                customer_cost_cents=10,
            )
            records.append(
                _usage_record(
                    action="voice_call",
                    execution_key=harness_exec.execution_key,
                    amount=1.0,
                )
            )
        attempt.usage_report = {
            "schema_version": "futureagi.harness-usage.v1",
            "records": records,
        }
        attempt.save(update_fields=["usage_report", "updated_at"])
        HostedHarnessCleanupReceipt.no_workspace_objects.create(
            attempt=attempt,
            provider_ref=f"sbx-{trial_count}",
            verified_absent=True,
            details={"usage_sealed_at": timezone.now().isoformat()},
        )
        with CaptureQueriesContext(connection) as queries:
            payload = get_run_cost(execution)
        assert payload["state"] == RunCostState.FINAL.value
        assert payload["credits_total"] == float(trial_count * 5)
        return len(queries)

    small_queries = _run_with_trials(2)
    large_queries = _run_with_trials(10)
    assert small_queries == large_queries
    assert large_queries <= 8
