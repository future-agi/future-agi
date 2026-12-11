"""Tests for the run cost read model and GET /simulate/v3/test-executions/{id}/cost/."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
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
    CallExecutionSnapshot,
    HostedHarnessAttempt,
    HostedHarnessBuilderTurnUsage,
    HostedHarnessCleanupReceipt,
    HostedHarnessConversation,
    HostedHarnessConversationMessage,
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
    ai_credit_usd: str = "0.01",
) -> None:
    from ee.usage.models.usage import PlanEntitlement, PlanPricing

    PlanEntitlement.no_workspace_objects.filter(
        feature__in=(
            "free_voice_sim_minutes",
            "free_voice_sim_minutes_minutes",
            "free_text_sim_tokens",
            "free_text_sim_tokens_tokens",
            "free_ai_credits",
            "free_ai_credits_credits",
        ),
        organization=organization,
    ).delete()
    PlanEntitlement.no_workspace_objects.bulk_create(
        [
            PlanEntitlement(
                feature=feature,
                plan="free",
                value_int=0,
                organization=organization,
            )
            for feature in (
                "free_voice_sim_minutes",
                "free_text_sim_tokens",
                "free_ai_credits",
            )
        ]
    )
    PlanPricing.no_workspace_objects.filter(
        dimension__in=("voice_sim_minutes", "text_sim_tokens", "ai_credits"),
        organization=organization,
    ).delete()
    PlanPricing.no_workspace_objects.bulk_create(
        [
            PlanPricing(
                dimension="voice_sim_minutes",
                tier_start=Decimal("0"),
                tier_end=None,
                price_per_unit=Decimal(voice_usd_per_min),
                display_unit="minutes",
                organization=organization,
            ),
            PlanPricing(
                dimension="text_sim_tokens",
                tier_start=Decimal("0"),
                tier_end=None,
                price_per_unit=Decimal(text_usd_per_token),
                display_unit="tokens",
                organization=organization,
            ),
            PlanPricing(
                dimension="ai_credits",
                tier_start=Decimal("0"),
                tier_end=None,
                price_per_unit=Decimal(ai_credit_usd),
                display_unit="credits",
                organization=organization,
            ),
        ]
    )


def _assert_contract_and_invariants(payload: Mapping[str, Any]) -> None:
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
    TestExecution.no_workspace_objects.filter(id=execution.id).update(created_at=t1)
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(created_at=t1)
    execution.refresh_from_db()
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
    assert large_queries <= 12


@pytest.mark.django_db
def test_real_evaluation_emitter_grading_charges_appear_in_run_cost(
    auth_client, organization, workspace, monkeypatch
):
    import json
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    import model_hub.views.utils.evals as evals_module
    from ee.usage.models.usage import UsageEventLog
    from model_hub.models.evals_metric import EvalTemplate
    from simulate.models import SimulateEvalConfig
    from simulate.services.test_executor import TestExecutor
    from simulate.temporal.activities.xl import _run_single_evaluation
    from tfc.constants.api_calls import APICallStatusChoices

    _seed_pricing(voice_usd_per_min="0.05")
    execution, job, attempt = _create_hosted_run(
        organization,
        workspace,
        connector=LiveAgentConnector.GITHUB.value,
        source_kind="github",
        job_state=HostedHarnessJob.State.COMPLETED,
        execution_status=TestExecution.ExecutionStatus.COMPLETED,
    )
    assert attempt is not None
    t0 = datetime(2026, 12, 4, 10, 0, 0, tzinfo=UTC)
    exec_one, call_one, _ = _add_trial(execution, job, attempt, scenario_key="eval-1")
    attempt.usage_report = {
        "schema_version": "futureagi.harness-usage.v1",
        "records": [
            _usage_record(
                action="voice_call",
                execution_key=exec_one.execution_key,
                amount=2.0,
                occurred_at=t0,
            ),
        ],
    }
    attempt.save(update_fields=["usage_report", "updated_at"])
    HostedHarnessCleanupReceipt.no_workspace_objects.create(
        attempt=attempt,
        provider_ref="sbx-real-eval",
        verified_absent=True,
        details={"usage_sealed_at": (t0 + timedelta(minutes=2)).isoformat()},
    )

    template = EvalTemplate.objects.create(
        name="Real Emitter Score Eval",
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "rule_prompt": "Score the call",
            "output": "Pass/Fail",
            "config": {},
        },
        organization=organization,
    )
    eval_cfg_one = SimulateEvalConfig.objects.create(
        name="Executor Eval",
        eval_template=template,
        run_test=execution.run_test,
        mapping={"transcript": "call.transcript"},
        config={},
        model="turing_large",
    )
    eval_cfg_two = SimulateEvalConfig.objects.create(
        name="Temporal Eval",
        eval_template=template,
        run_test=execution.run_test,
        mapping={"transcript": "call.transcript"},
        config={},
        model="turing_large",
    )

    class FakeEvaluator:
        cost = {"total_cost": 0.12}  # 12 AI credits at $0.01/credit
        token_usage = {"prompt_tokens": 100, "completion_tokens": 20}

        def __init__(self, **_kwargs):
            pass

        def run(self, **_kwargs):
            return SimpleNamespace(
                eval_results=[
                    {
                        "data": {"input": "hello"},
                        "failure": None,
                        "reason": "good",
                        "runtime": 0.01,
                        "model": "turing_large",
                        "metrics": None,
                        "metadata": None,
                    }
                ]
            )

    def _fake_log_and_deduct(organization, api_call_type, config=None, **_kw):
        return SimpleNamespace(
            log_id=str(uuid.uuid4()),
            config=json.dumps(config or {}, default=str),
            status=APICallStatusChoices.PROCESSING.value,
            input_token_count=0,
            save=MagicMock(),
        )

    emitted_events = []

    def _capture_emit(event):
        emitted_events.append(event)

    monkeypatch.setattr(evals_module, "CustomPromptEvaluator", FakeEvaluator)
    monkeypatch.setattr(
        "evaluations.engine.registry.get_eval_class",
        lambda *_args, **_kwargs: FakeEvaluator,
    )
    monkeypatch.setattr(
        "model_hub.views.utils.evals.EvaluationRunner.map_fields",
        lambda *_args, **_kwargs: {"transcript": "Customer asked for a refund."},
    )
    monkeypatch.setattr(
        "model_hub.views.utils.evals.EvaluationRunner.format_output",
        lambda *_args, **_kwargs: 0.9,
    )
    monkeypatch.setattr(
        "model_hub.utils.eval_input_validation.validate_eval_inputs",
        lambda _template, run_kwargs, **_kw: (None, run_kwargs),
    )
    monkeypatch.setattr(evals_module, "close_old_connections", lambda: None)
    monkeypatch.setattr(
        "model_hub.views.eval_runner.close_old_connections", lambda: None
    )
    monkeypatch.setattr(
        evals_module, "log_and_deduct_cost_for_api_request", _fake_log_and_deduct
    )
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda *_args, **_kwargs: SimpleNamespace(allowed=True),
    )
    monkeypatch.setattr("ee.usage.services.emitter.emit", _capture_emit)
    monkeypatch.setattr(
        "simulate.services.test_executor.close_old_connections", lambda: None
    )
    monkeypatch.setattr(
        "simulate.temporal.activities.xl.close_old_connections", lambda: None
    )

    transcript = {"transcript": "Customer asked for a refund."}
    TestExecutor()._run_single_simulate_evaluation(eval_cfg_one, call_one, transcript)
    _run_single_evaluation(eval_cfg_two, call_one, transcript)

    # Also exercise the Jev evaluator emitter via _emit_jev_usage_billed with attribution properties.
    from ee.evals.llm.jev_evaluator.evaluator import JevEvaluator
    from sdk.utils.helpers import _emit_jev_usage_billed

    jev_client = MagicMock()
    jev_client.evaluate.return_value = {
        "model": "jev-1.13.0",
        "answers": {"q1": {"type": "noul", "noul": 0.9}},
        "usage": {"input_tokens": 50, "output_tokens": 10},
    }
    jev_client.attempts = [
        {
            "attempt": 1,
            "outcome": "success",
            "usage": {"input_tokens": 50, "output_tokens": 10},
        }
    ]
    jev_client.attempt = 1
    jev_client.gateway_request_id = None
    jev_eval = JevEvaluator(rule_prompt="Judge", model="jev-latest", client=jev_client)
    jev_eval._evaluate()
    monkeypatch.setattr("ee.jev.metering.credits_per_answer", lambda: 4.0)
    jev_billed = _emit_jev_usage_billed(
        jev_eval,
        org_id=str(organization.id),
        run_id=str(uuid.uuid4()),
        extra_properties={
            "test_execution_id": str(execution.id),
            "call_execution_id": str(call_one.id),
        },
    )
    assert jev_billed == 4.0

    assert len(emitted_events) == 3
    # Verify real run_eval_func kept source_id=template.id while attaching run/call ids.
    for non_jev_event in emitted_events[:2]:
        assert non_jev_event.properties["source_id"] == str(template.id)
        assert non_jev_event.properties["test_execution_id"] == str(execution.id)
        assert non_jev_event.properties["call_execution_id"] == str(call_one.id)
        assert non_jev_event.amount > 0

    TestExecution.no_workspace_objects.filter(id=execution.id).update(created_at=t0)
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(created_at=t0)
    execution.refresh_from_db()
    # Persist each emitted UsageEvent verbatim without manual property edits.
    expected_grading_credits = Decimal("0")
    for idx, event in enumerate(emitted_events):
        amount_dec = Decimal(str(event.amount))
        expected_grading_credits += amount_dec
        event_ts = t0 + timedelta(seconds=30 + idx)
        UsageEventLog.objects.create(
            event_id=uuid.UUID(str(event.event_id)),
            organization=organization,
            workspace=workspace,
            event_type=str(event.event_type),
            dimension="ai_credits",
            amount_raw=amount_dec,
            amount_display=amount_dec,
            period="2026-12",
            timestamp=event_ts,
            properties=dict(event.properties),
            status="success",
            cost_estimate=(amount_dec * Decimal("0.01")).quantize(Decimal("0.0001")),
        )

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        resp = auth_client.get(_cost_url(execution.id))
        assert resp.status_code == status.HTTP_200_OK
        data = resp.json()
        _assert_contract_and_invariants(data)
        assert data["state"] == RunCostState.FINAL.value
        actions = {row["action"]: row for row in data["by_action"]}
        assert "grading" in actions
        assert actions["grading"]["quantity"] == 3.0
        assert actions["grading"]["credits"] == pytest.approx(
            float(expected_grading_credits)
        )
        # 2 voice min @ 5 credits/min = 10 credits + real emitted grading credits.
        assert data["credits_total"] == pytest.approx(
            float(Decimal("10") + expected_grading_credits)
        )


@pytest.mark.django_db
def test_free_tier_usage_displays_zero_credits_and_finalizes_cleanly(
    auth_client, organization, workspace
):
    from ee.usage.models.usage import PlanPricing

    PlanPricing.no_workspace_objects.filter(
        dimension="voice_sim_minutes",
        organization__isnull=True,
    ).delete()
    PlanPricing.no_workspace_objects.bulk_create(
        [
            PlanPricing(
                dimension="voice_sim_minutes",
                tier_start=Decimal("0"),
                tier_end=Decimal("60"),
                price_per_unit=Decimal("0"),
                display_unit="minutes",
                organization=None,
            ),
            PlanPricing(
                dimension="voice_sim_minutes",
                tier_start=Decimal("60"),
                tier_end=None,
                price_per_unit=Decimal("0.08"),
                display_unit="minutes",
                organization=None,
            ),
        ]
    )

    execution, job, attempt = _create_hosted_run(
        organization,
        workspace,
        connector=LiveAgentConnector.GITHUB.value,
        source_kind="github",
        job_state=HostedHarnessJob.State.COMPLETED,
        execution_status=TestExecution.ExecutionStatus.COMPLETED,
    )
    assert attempt is not None
    t0 = datetime(2026, 12, 4, 10, 0, 0, tzinfo=UTC)
    exec_one, _, _ = _add_trial(execution, job, attempt, scenario_key="free-voice")
    attempt.usage_report = {
        "schema_version": "futureagi.harness-usage.v1",
        "records": [
            _usage_record(
                action="voice_call",
                execution_key=exec_one.execution_key,
                amount=10.0,
                occurred_at=t0,
            )
        ],
    }
    attempt.save(update_fields=["usage_report", "updated_at"])
    HostedHarnessCleanupReceipt.no_workspace_objects.create(
        attempt=attempt,
        provider_ref="sbx-free-tier",
        verified_absent=True,
        details={"usage_sealed_at": (t0 + timedelta(minutes=1)).isoformat()},
    )

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        resp = auth_client.get(_cost_url(execution.id))
        assert resp.status_code == status.HTTP_200_OK
        data = resp.json()
        _assert_contract_and_invariants(data)
        assert data["state"] == RunCostState.FINAL.value
        assert data["credits_total"] == 0.0
        assert len(data["by_action"]) == 1
        assert data["by_action"][0]["action"] == "voice_call"
        assert data["by_action"][0]["quantity"] == 10.0
        assert data["by_action"][0]["rate"] == 0.0
        assert data["by_action"][0]["credits"] == 0.0


@pytest.mark.django_db
def test_zero_price_org_override_beats_paid_default_pricing(
    auth_client, organization, workspace
):
    from ee.usage.models.usage import PlanPricing, UsageEventLog

    _seed_pricing(voice_usd_per_min="0.08")
    assert PlanPricing.no_workspace_objects.filter(
        dimension="voice_sim_minutes",
        organization__isnull=True,
        price_per_unit=Decimal("0.08"),
    ).exists()
    PlanPricing.no_workspace_objects.filter(
        dimension="voice_sim_minutes",
        organization=organization,
    ).delete()
    PlanPricing.no_workspace_objects.create(
        dimension="voice_sim_minutes",
        tier_start=Decimal("0"),
        tier_end=None,
        price_per_unit=Decimal("0"),
        display_unit="minutes",
        organization=organization,
    )

    t0 = datetime(2026, 12, 4, 10, 0, 0, tzinfo=UTC)
    # Even with 100 prior minutes consumed earlier in the month, org override is $0.
    UsageEventLog.objects.create(
        event_id=uuid.uuid4(),
        organization=organization,
        workspace=workspace,
        event_type="voice_call",
        dimension="voice_sim_minutes",
        amount_raw=Decimal("100"),
        amount_display=Decimal("100"),
        period="2026-12",
        timestamp=t0 - timedelta(hours=2),
        properties={"source": "rl_environment", "test_execution_id": str(uuid.uuid4())},
        status="success",
        cost_estimate=Decimal("0"),
    )

    execution, job, attempt = _create_hosted_run(
        organization,
        workspace,
        connector=LiveAgentConnector.GITHUB.value,
        source_kind="github",
        job_state=HostedHarnessJob.State.COMPLETED,
        execution_status=TestExecution.ExecutionStatus.COMPLETED,
    )
    assert attempt is not None
    exec_one, _, _ = _add_trial(execution, job, attempt, scenario_key="org-zero")
    attempt.usage_report = {
        "schema_version": "futureagi.harness-usage.v1",
        "records": [
            _usage_record(
                action="voice_call",
                execution_key=exec_one.execution_key,
                amount=10.0,
                occurred_at=t0,
            )
        ],
    }
    attempt.save(update_fields=["usage_report", "updated_at"])
    HostedHarnessCleanupReceipt.no_workspace_objects.create(
        attempt=attempt,
        provider_ref="sbx-zero-override",
        verified_absent=True,
        details={"usage_sealed_at": (t0 + timedelta(minutes=1)).isoformat()},
    )

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        resp = auth_client.get(_cost_url(execution.id))
        assert resp.status_code == status.HTTP_200_OK
        data = resp.json()
        _assert_contract_and_invariants(data)
        assert data["state"] == RunCostState.FINAL.value
        assert data["credits_total"] == 0.0
        assert data["by_action"][0]["quantity"] == 10.0
        assert data["by_action"][0]["rate"] == 0.0
        assert data["by_action"][0]["credits"] == 0.0


@pytest.mark.django_db
def test_crossing_free_and_paid_tier_boundaries_uses_prior_period_usage(
    auth_client, organization, workspace
):
    from ee.usage.models.usage import (
        PlanEntitlement,
        PlanPricing,
        UsageEventLog,
        UsageSummary,
    )

    PlanPricing.no_workspace_objects.filter(
        dimension="voice_sim_minutes",
        organization__isnull=True,
    ).delete()
    PlanPricing.no_workspace_objects.bulk_create(
        [
            PlanPricing(
                dimension="voice_sim_minutes",
                tier_start=Decimal("0"),
                tier_end=Decimal("60"),
                price_per_unit=Decimal("0"),
                display_unit="minutes",
                organization=None,
            ),
            PlanPricing(
                dimension="voice_sim_minutes",
                tier_start=Decimal("60"),
                tier_end=Decimal("100"),
                price_per_unit=Decimal("0.08"),
                display_unit="minutes",
                organization=None,
            ),
            PlanPricing(
                dimension="voice_sim_minutes",
                tier_start=Decimal("100"),
                tier_end=None,
                price_per_unit=Decimal("0.05"),
                display_unit="minutes",
                organization=None,
            ),
        ]
    )

    t0 = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)
    # 55 prior minutes in the same billing period before this run.
    UsageEventLog.objects.create(
        event_id=uuid.uuid4(),
        organization=organization,
        workspace=workspace,
        event_type="voice_call",
        dimension="voice_sim_minutes",
        amount_raw=Decimal("55"),
        amount_display=Decimal("55"),
        period="2026-12",
        timestamp=t0 - timedelta(hours=1),
        properties={"source": "rl_environment", "test_execution_id": str(uuid.uuid4())},
        status="success",
        cost_estimate=Decimal("0"),
    )
    # Later unrelated run after t0 must NOT distort this run's tier allocation.
    UsageEventLog.objects.create(
        event_id=uuid.uuid4(),
        organization=organization,
        workspace=workspace,
        event_type="voice_call",
        dimension="voice_sim_minutes",
        amount_raw=Decimal("200"),
        amount_display=Decimal("200"),
        period="2026-12",
        timestamp=t0 + timedelta(hours=3),
        properties={"source": "rl_environment", "test_execution_id": str(uuid.uuid4())},
        status="success",
        cost_estimate=Decimal("10.0000"),
    )

    execution, job, attempt = _create_hosted_run(
        organization,
        workspace,
        connector=LiveAgentConnector.GITHUB.value,
        source_kind="github",
        job_state=HostedHarnessJob.State.COMPLETED,
        execution_status=TestExecution.ExecutionStatus.COMPLETED,
    )
    assert attempt is not None
    HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
        created_at=t0 - timedelta(minutes=1),
        expires_at=t0 + timedelta(hours=1),
    )
    attempt.refresh_from_db()
    exec_one, _, _ = _add_trial(execution, job, attempt, scenario_key="cross-1")
    exec_two, _, _ = _add_trial(execution, job, attempt, scenario_key="cross-2")
    # 20 min (55 -> 75: 5 free + 15 @ $0.08 = 120 cr) + 30 min (75 -> 105: 25 @ $0.08 + 5 @ $0.05 = 225 cr) = 345 cr.
    attempt.usage_report = {
        "schema_version": "futureagi.harness-usage.v1",
        "records": [
            _usage_record(
                action="voice_call",
                execution_key=exec_one.execution_key,
                amount=20.0,
                occurred_at=t0,
            ),
            _usage_record(
                action="voice_call",
                execution_key=exec_two.execution_key,
                amount=30.0,
                occurred_at=t0 + timedelta(minutes=1),
            ),
        ],
    }
    attempt.save(update_fields=["usage_report", "updated_at"])
    HostedHarnessCleanupReceipt.no_workspace_objects.create(
        attempt=attempt,
        provider_ref="sbx-tier-cross",
        verified_absent=True,
        details={"usage_sealed_at": (t0 + timedelta(minutes=2)).isoformat()},
    )

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        resp = auth_client.get(_cost_url(execution.id))
        assert resp.status_code == status.HTTP_200_OK
        data = resp.json()
        _assert_contract_and_invariants(data)
        assert data["state"] == RunCostState.FINAL.value
        assert data["credits_total"] == 345.0
        assert data["by_action"][0]["quantity"] == 50.0
        assert data["by_action"][0]["credits"] == 345.0
        assert data["by_action"][0]["rate"] == pytest.approx(6.9)

    # Also verify PlanEntitlement free allowance + UsageSummary prior usage on a fresh org.
    other_org = Organization.objects.create(
        name="Entitlement Tier Org",
        display_name="Entitlement Tier Org",
    )
    other_user = User.objects.create_user(
        email=f"ent-{uuid.uuid4().hex[:6]}@example.com",
        password="testpassword",
        organization=other_org,
    )
    other_ws = Workspace.objects.create(
        name="Ent WS", organization=other_org, created_by=other_user
    )
    PlanPricing.no_workspace_objects.bulk_create(
        [
            PlanPricing(
                dimension="text_sim_tokens",
                tier_start=Decimal("0"),
                tier_end=None,
                price_per_unit=Decimal("0.001"),  # 0.1 credits / token
                display_unit="tokens",
                organization=None,
            )
        ]
    )
    PlanEntitlement.no_workspace_objects.bulk_create(
        [
            PlanEntitlement(
                feature="free_text_sim_tokens",
                plan="free",
                value_int=100,
                organization=None,
            )
        ]
    )
    UsageSummary.no_workspace_objects.create(
        organization=other_org,
        dimension="text_sim_tokens",
        period="2026-12",
        total_usage=Decimal("90"),
        total_usage_raw=Decimal("90"),
        last_flushed_at=t0,
    )
    exec_ent, job_ent, attempt_ent = _create_hosted_run(
        other_org,
        other_ws,
        connector=LiveAgentConnector.GITHUB.value,
        source_kind="github",
        job_state=HostedHarnessJob.State.COMPLETED,
        execution_status=TestExecution.ExecutionStatus.COMPLETED,
    )
    assert attempt_ent is not None
    HostedHarnessAttempt.no_workspace_objects.filter(id=attempt_ent.id).update(
        created_at=t0 - timedelta(minutes=1),
        expires_at=t0 + timedelta(hours=1),
    )
    attempt_ent.refresh_from_db()
    he_ent, _, _ = _add_trial(exec_ent, job_ent, attempt_ent, scenario_key="ent-1")
    attempt_ent.usage_report = {
        "schema_version": "futureagi.harness-usage.v1",
        "records": [
            _usage_record(
                action="text_call",
                execution_key=he_ent.execution_key,
                amount=25,
                occurred_at=t0,
            )
        ],
    }
    attempt_ent.save(update_fields=["usage_report", "updated_at"])
    HostedHarnessCleanupReceipt.no_workspace_objects.create(
        attempt=attempt_ent,
        provider_ref="sbx-ent",
        verified_absent=True,
        details={"usage_sealed_at": (t0 + timedelta(minutes=1)).isoformat()},
    )
    # 90 prior + 25 = 115 -> 10 free + 15 paid @ 0.1 credits/token = 1.5 credits.
    ent_payload = get_run_cost(exec_ent)
    _assert_contract_and_invariants(ent_payload)
    assert ent_payload["state"] == RunCostState.FINAL.value
    assert ent_payload["credits_total"] == 1.5


@pytest.mark.django_db
def test_unresolved_pricing_keeps_sealed_run_provisional_until_charge_settles(
    auth_client, organization, workspace
):
    from ee.usage.models.usage import PlanEntitlement, PlanPricing, UsageEventLog

    PlanEntitlement.no_workspace_objects.filter(
        feature__in=("free_voice_sim_minutes", "free_voice_sim_minutes_minutes")
    ).delete()
    PlanPricing.no_workspace_objects.filter(dimension="voice_sim_minutes").delete()

    execution, job, attempt = _create_hosted_run(
        organization,
        workspace,
        connector=LiveAgentConnector.GITHUB.value,
        source_kind="github",
        job_state=HostedHarnessJob.State.COMPLETED,
        execution_status=TestExecution.ExecutionStatus.COMPLETED,
    )
    assert attempt is not None
    t0 = datetime(2026, 12, 4, 10, 0, 0, tzinfo=UTC)
    exec_one, _, _ = _add_trial(execution, job, attempt, scenario_key="unpriced-1")
    record_id = "unpriced-rec-1"
    attempt.usage_report = {
        "schema_version": "futureagi.harness-usage.v1",
        "records": [
            _usage_record(
                action="voice_call",
                execution_key=exec_one.execution_key,
                amount=5.0,
                occurred_at=t0,
                record_id=record_id,
            )
        ],
    }
    attempt.save(update_fields=["usage_report", "updated_at"])
    HostedHarnessCleanupReceipt.no_workspace_objects.create(
        attempt=attempt,
        provider_ref="sbx-unpriced",
        verified_absent=True,
        details={"usage_sealed_at": (t0 + timedelta(minutes=1)).isoformat()},
    )

    with (
        override_settings(SIMULATE_LIVE_VIEW_ENABLED=True),
        patch(
            "ee.usage.services.config.BillingConfig.get_pricing_tiers",
            return_value=[],
        ),
    ):
        provisional_resp = auth_client.get(_cost_url(execution.id))
        assert provisional_resp.status_code == status.HTTP_200_OK
        provisional_data = provisional_resp.json()
        _assert_contract_and_invariants(provisional_data)
        assert provisional_data["state"] == RunCostState.PROVISIONAL.value
        assert "pricing" in provisional_data["final_reason"].lower()

        TestExecution.no_workspace_objects.filter(id=execution.id).update(created_at=t0)
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(created_at=t0)
        # Once the billing consumer persists the authoritative charge amount, cost finalizes.
        UsageEventLog.objects.create(
            event_id=uuid.uuid5(attempt.id, record_id),
            organization=organization,
            workspace=workspace,
            event_type="voice_call",
            dimension="voice_sim_minutes",
            amount_raw=Decimal("5"),
            amount_display=Decimal("5"),
            period="2026-12",
            timestamp=t0,
            properties={
                "test_execution_id": str(execution.id),
                "harness_job_id": str(job.id),
            },
            status="success",
            cost_estimate=Decimal("0.5000"),
        )
        final_resp = auth_client.get(_cost_url(execution.id))
        assert final_resp.status_code == status.HTTP_200_OK
        final_data = final_resp.json()
        _assert_contract_and_invariants(final_data)
        assert final_data["state"] == RunCostState.FINAL.value
        assert final_data["credits_total"] == 50.0


@pytest.mark.django_db
def test_interleaved_org_runs_price_each_event_against_preceding_org_usage(
    auth_client, organization, workspace
):
    from ee.usage.models.usage import PlanPricing, UsageEventLog

    PlanPricing.no_workspace_objects.filter(
        dimension="voice_sim_minutes",
        organization__isnull=True,
    ).delete()
    PlanPricing.no_workspace_objects.bulk_create(
        [
            PlanPricing(
                dimension="voice_sim_minutes",
                tier_start=Decimal("0"),
                tier_end=Decimal("60"),
                price_per_unit=Decimal("0"),
                display_unit="minutes",
                organization=None,
            ),
            PlanPricing(
                dimension="voice_sim_minutes",
                tier_start=Decimal("60"),
                tier_end=None,
                price_per_unit=Decimal("0.08"),
                display_unit="minutes",
                organization=None,
            ),
        ]
    )

    t0 = datetime(2026, 12, 4, 10, 0, 0, tzinfo=UTC)
    # Run B (another org run) consumes 60 free minutes BETWEEN Run A's two events.
    UsageEventLog.objects.create(
        event_id=uuid.uuid4(),
        organization=organization,
        workspace=workspace,
        event_type="voice_call",
        dimension="voice_sim_minutes",
        amount_raw=Decimal("60"),
        amount_display=Decimal("60"),
        period="2026-12",
        timestamp=t0 + timedelta(minutes=5),
        properties={
            "source": "rl_environment",
            "test_execution_id": str(uuid.uuid4()),
        },
        status="success",
        cost_estimate=Decimal("0.8000"),
    )
    # Run C (later org run after Run A finishes) must not affect Run A.
    UsageEventLog.objects.create(
        event_id=uuid.uuid4(),
        organization=organization,
        workspace=workspace,
        event_type="voice_call",
        dimension="voice_sim_minutes",
        amount_raw=Decimal("50"),
        amount_display=Decimal("50"),
        period="2026-12",
        timestamp=t0 + timedelta(minutes=20),
        properties={
            "source": "rl_environment",
            "test_execution_id": str(uuid.uuid4()),
        },
        status="success",
        cost_estimate=Decimal("4.0000"),
    )

    execution, job, attempt = _create_hosted_run(
        organization,
        workspace,
        connector=LiveAgentConnector.GITHUB.value,
        source_kind="github",
        job_state=HostedHarnessJob.State.COMPLETED,
        execution_status=TestExecution.ExecutionStatus.COMPLETED,
    )
    assert attempt is not None
    # Anchor attempt lifetime around t0 so _bounded_usage_timestamp preserves exact event times.
    HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
        created_at=t0 - timedelta(minutes=1),
        expires_at=t0 + timedelta(hours=1),
    )
    attempt.refresh_from_db()

    exec_one, _, _ = _add_trial(execution, job, attempt, scenario_key="interleaved-1")
    exec_two, _, _ = _add_trial(execution, job, attempt, scenario_key="interleaved-2")
    # Event 1: 10 min at 10:00 (org 0 -> 10, all free = 0 credits).
    # Run B:   60 min at 10:05 (org 10 -> 70).
    # Event 2: 10 min at 10:10 (org 70 -> 80, all paid @ $0.08/min = 80 credits).
    attempt.usage_report = {
        "schema_version": "futureagi.harness-usage.v1",
        "records": [
            _usage_record(
                action="voice_call",
                execution_key=exec_one.execution_key,
                amount=10.0,
                occurred_at=t0,
            ),
            _usage_record(
                action="voice_call",
                execution_key=exec_two.execution_key,
                amount=10.0,
                occurred_at=t0 + timedelta(minutes=10),
            ),
        ],
    }
    attempt.save(update_fields=["usage_report", "updated_at"])
    HostedHarnessCleanupReceipt.no_workspace_objects.create(
        attempt=attempt,
        provider_ref="sbx-interleaved",
        verified_absent=True,
        details={"usage_sealed_at": (t0 + timedelta(minutes=12)).isoformat()},
    )

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        resp = auth_client.get(_cost_url(execution.id))
        assert resp.status_code == status.HTTP_200_OK
        data = resp.json()
        _assert_contract_and_invariants(data)
        assert data["state"] == RunCostState.FINAL.value
        assert data["credits_total"] == 80.0
        assert data["by_action"][0]["action"] == "voice_call"
        assert data["by_action"][0]["quantity"] == 20.0
        assert data["by_action"][0]["credits"] == 80.0
        assert data["by_action"][0]["rate"] == pytest.approx(4.0)

    # Also verify partial boundary crossing with both prior and interleaved runs.
    org_two = Organization.objects.create(
        name="Interleaved Partial Org",
        display_name="Interleaved Partial Org",
    )
    user_two = User.objects.create_user(
        email=f"interleaved-{uuid.uuid4().hex[:6]}@example.com",
        password="testpassword",
        organization=org_two,
    )
    ws_two = Workspace.objects.create(
        name="Interleaved WS", organization=org_two, created_by=user_two
    )
    # 20 prior min at 09:00 + Run A 10 min at 10:00 (20->30, 0 cr)
    # + Run B 25 min at 10:05 (30->55)
    # + Run A 10 min at 10:10 (55->65: 5 free + 5 @ $0.08 = 40 cr).
    UsageEventLog.objects.create(
        event_id=uuid.uuid4(),
        organization=org_two,
        workspace=ws_two,
        event_type="voice_call",
        dimension="voice_sim_minutes",
        amount_raw=Decimal("20"),
        amount_display=Decimal("20"),
        period="2026-12",
        timestamp=t0 - timedelta(hours=1),
        properties={
            "source": "rl_environment",
            "test_execution_id": str(uuid.uuid4()),
        },
        status="success",
        cost_estimate=Decimal("0"),
    )
    UsageEventLog.objects.create(
        event_id=uuid.uuid4(),
        organization=org_two,
        workspace=ws_two,
        event_type="voice_call",
        dimension="voice_sim_minutes",
        amount_raw=Decimal("25"),
        amount_display=Decimal("25"),
        period="2026-12",
        timestamp=t0 + timedelta(minutes=5),
        properties={
            "source": "rl_environment",
            "test_execution_id": str(uuid.uuid4()),
        },
        status="success",
        cost_estimate=Decimal("0"),
    )
    exec_p, job_p, attempt_p = _create_hosted_run(
        org_two,
        ws_two,
        connector=LiveAgentConnector.GITHUB.value,
        source_kind="github",
        job_state=HostedHarnessJob.State.COMPLETED,
        execution_status=TestExecution.ExecutionStatus.COMPLETED,
    )
    assert attempt_p is not None
    HostedHarnessAttempt.no_workspace_objects.filter(id=attempt_p.id).update(
        created_at=t0 - timedelta(minutes=1),
        expires_at=t0 + timedelta(hours=1),
    )
    attempt_p.refresh_from_db()
    hp1, _, _ = _add_trial(exec_p, job_p, attempt_p, scenario_key="partial-1")
    hp2, _, _ = _add_trial(exec_p, job_p, attempt_p, scenario_key="partial-2")
    attempt_p.usage_report = {
        "schema_version": "futureagi.harness-usage.v1",
        "records": [
            _usage_record(
                action="voice_call",
                execution_key=hp1.execution_key,
                amount=10.0,
                occurred_at=t0,
            ),
            _usage_record(
                action="voice_call",
                execution_key=hp2.execution_key,
                amount=10.0,
                occurred_at=t0 + timedelta(minutes=10),
            ),
        ],
    }
    attempt_p.save(update_fields=["usage_report", "updated_at"])
    HostedHarnessCleanupReceipt.no_workspace_objects.create(
        attempt=attempt_p,
        provider_ref="sbx-partial-interleaved",
        verified_absent=True,
        details={"usage_sealed_at": (t0 + timedelta(minutes=12)).isoformat()},
    )
    partial_payload = get_run_cost(exec_p)
    _assert_contract_and_invariants(partial_payload)
    assert partial_payload["state"] == RunCostState.FINAL.value
    assert partial_payload["credits_total"] == 40.0


@pytest.mark.django_db
def test_retried_receipt_history_preserves_earlier_provider_charge_and_pending_state(
    auth_client, organization, workspace
):
    from simulate.services.call_rerun import call_snapshot, clear_call_for_rerun

    _seed_pricing(voice_usd_per_min="0.05")
    execution, job, attempt_one = _create_hosted_run(
        organization,
        workspace,
        connector=LiveAgentConnector.VAPI.value,
        source_kind="provider",
        job_state=HostedHarnessJob.State.COMPLETED,
        execution_status=TestExecution.ExecutionStatus.COMPLETED,
    )
    assert attempt_one is not None
    t0 = datetime(2026, 12, 4, 14, 0, 0, tzinfo=UTC)
    t1 = t0 + timedelta(minutes=5)

    # Use a >50 char customer provider call ID (different from simulator service_provider_call_id)
    # to prove real call_snapshot() / clear_call_for_rerun() preserves customer_call_id verbatim.
    earlier_customer_call_id = "vapi-customer-call-" + "x" * 45

    harness_exec, call_row, current_receipt = _add_trial(
        execution,
        job,
        attempt_one,
        scenario_key="retry-1",
        customer_cost_cents=None,
        target_cost_cents=None,
    )
    call_row.service_provider_call_id = "sim-twilio-attempt-1"
    call_row.customer_call_id = earlier_customer_call_id
    call_row.customer_cost_cents = None
    call_row.save(
        update_fields=[
            "service_provider_call_id",
            "customer_call_id",
            "customer_cost_cents",
            "updated_at",
        ]
    )

    # Run the real rerun path (clear_call_for_rerun -> call_snapshot) while Attempt 1's
    # provider cost is still unreported (customer_cost_cents=None).
    clear_call_for_rerun(call_row)
    real_snapshot = CallExecutionSnapshot.no_workspace_objects.get(
        call_execution=call_row,
        rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
    )
    assert real_snapshot.customer_call_id == earlier_customer_call_id
    assert real_snapshot.service_provider_call_id == "sim-twilio-attempt-1"
    assert real_snapshot.customer_cost_cents is None

    attempt_one_body = {
        "scenario_key": harness_exec.execution_key,
        "status": "passed",
        "call": {
            "started": True,
            "ended_at": (t0 + timedelta(minutes=1)).isoformat(),
            "target_metrics": {"provider_call_id": earlier_customer_call_id},
        },
    }
    attempt_one.receipt_history = {
        harness_exec.execution_key: {
            "status": "passed",
            "body": attempt_one_body,
            "attempt_number": 1,
            "digest": "sha256:" + "1" * 64,
        }
    }
    attempt_one.usage_report = {
        "schema_version": "futureagi.harness-usage.v1",
        "records": [
            _usage_record(
                action="voice_call",
                execution_key=harness_exec.execution_key,
                amount=2.0,
                occurred_at=t0,
            )
        ],
    }
    attempt_one.save(update_fields=["receipt_history", "usage_report", "updated_at"])
    HostedHarnessCleanupReceipt.no_workspace_objects.create(
        attempt=attempt_one,
        provider_ref="sbx-retry-1",
        verified_absent=True,
        details={"usage_sealed_at": (t0 + timedelta(minutes=2)).isoformat()},
    )

    # Attempt 2 retries "retry-1" and replaces the current HostedHarnessReceipt in place
    # with Vapi call "vapi-call-2" reporting 80 cents ($0.80).
    attempt_two = HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=2,
        token_hash="5" * 64,
        fence_hash="6" * 64,
        expires_at=timezone.now() + timedelta(hours=1),
        state=HostedHarnessAttempt.State.COMPLETED,
        usage_report={
            "schema_version": "futureagi.harness-usage.v1",
            "records": [
                _usage_record(
                    action="voice_call",
                    execution_key=harness_exec.execution_key,
                    amount=3.0,
                    occurred_at=t1,
                )
            ],
        },
    )
    job.current_attempt_number = 2
    job.save(update_fields=["current_attempt_number", "updated_at"])
    current_receipt.attempt = attempt_two
    current_receipt.attempt_number = 2
    current_receipt.body = {
        "scenario_key": harness_exec.execution_key,
        "status": "passed",
        "call": {
            "started": True,
            "ended_at": (t1 + timedelta(minutes=1)).isoformat(),
            "target_metrics": {
                "provider_call_id": "vapi-call-2",
                "cost_cents": 80,
            },
        },
    }
    current_receipt.save(
        update_fields=["attempt", "attempt_number", "body", "updated_at"]
    )
    call_row.status = CallExecution.CallStatus.COMPLETED
    call_row.service_provider_call_id = "sim-twilio-attempt-2"
    call_row.customer_call_id = "vapi-call-2"
    call_row.customer_cost_cents = 80
    call_row.save(
        update_fields=[
            "status",
            "service_provider_call_id",
            "customer_call_id",
            "customer_cost_cents",
            "updated_at",
        ]
    )
    HostedHarnessCleanupReceipt.no_workspace_objects.create(
        attempt=attempt_two,
        provider_ref="sbx-retry-2",
        verified_absent=True,
        details={"usage_sealed_at": (t1 + timedelta(minutes=2)).isoformat()},
    )

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        # 1. Both attempts are sealed and Attempt 2 reported $0.80, but Attempt 1's
        #    historical Vapi call has no reported cost yet -> MUST stay provisional!
        pending_resp = auth_client.get(_cost_url(execution.id))
        assert pending_resp.status_code == status.HTTP_200_OK
        pending_data = pending_resp.json()
        _assert_contract_and_invariants(pending_data)
        assert pending_data["state"] == RunCostState.PROVISIONAL.value
        assert "Vapi" in pending_data["final_reason"]
        assert pending_data["credits_total"] == 25.0
        vapi_pending = next(
            row for row in pending_data["not_in_total"] if "Vapi" in row["item"]
        )
        assert vapi_pending["status"] == RunCostNotInTotalStatus.PENDING.value
        assert vapi_pending["amount"] == 0.8
        assert vapi_pending["currency"] == "USD"

        # 2. Now simulate the real rerun snapshot path where Attempt 1 already had
        #    customer_cost_cents=45 when call_snapshot() captured it (matched via customer_call_id,
        #    while service_provider_call_id holds the distinct simulator SID).
        real_snapshot.delete()
        call_row_for_snap = CallExecution.no_workspace_objects.get(id=call_row.id)
        call_row_for_snap.service_provider_call_id = "sim-twilio-attempt-1"
        call_row_for_snap.customer_call_id = earlier_customer_call_id
        call_row_for_snap.customer_cost_cents = 45
        settled_snapshot = call_snapshot(call_row_for_snap)
        settled_snapshot.save()
        assert settled_snapshot.customer_call_id == earlier_customer_call_id
        assert settled_snapshot.service_provider_call_id == "sim-twilio-attempt-1"

        settled_snapshot_resp = auth_client.get(_cost_url(execution.id))
        assert settled_snapshot_resp.status_code == status.HTTP_200_OK
        settled_snapshot_data = settled_snapshot_resp.json()
        _assert_contract_and_invariants(settled_snapshot_data)
        assert settled_snapshot_data["state"] == RunCostState.FINAL.value
        vapi_settled = next(
            row
            for row in settled_snapshot_data["not_in_total"]
            if "Vapi" in row["item"]
        )
        assert (
            vapi_settled["status"] == RunCostNotInTotalStatus.BILLED_BY_PROVIDER.value
        )
        assert vapi_settled["amount"] == 1.25
        assert vapi_settled["currency"] == "USD"

        # 3. Also verify historical receipt's own target_metrics.cost_cents works without
        #    a snapshot, AND an infrastructure failure on Attempt 2 never drops Attempt 1's charge.
        settled_snapshot.delete()
        attempt_one.receipt_history = {
            harness_exec.execution_key: {
                "status": "passed",
                "body": {
                    "scenario_key": harness_exec.execution_key,
                    "status": "passed",
                    "call": {
                        "started": True,
                        "ended_at": (t0 + timedelta(minutes=1)).isoformat(),
                        "target_metrics": {
                            "provider_call_id": earlier_customer_call_id,
                            "cost_cents": 45,
                        },
                    },
                },
                "attempt_number": 1,
                "digest": "sha256:" + "1" * 64,
            }
        }
        attempt_one.save(update_fields=["receipt_history", "updated_at"])
        current_receipt.status = "error"
        current_receipt.body = {
            "scenario_key": harness_exec.execution_key,
            "status": "error",
            "failure": {"domain": "infrastructure", "code": "sandbox_timeout"},
            "call": {"started": False},
        }
        current_receipt.save(update_fields=["status", "body", "updated_at"])
        attempt_two.usage_report = {
            "schema_version": "futureagi.harness-usage.v1",
            "records": [],
        }
        attempt_two.save(update_fields=["usage_report", "updated_at"])

        preserved_resp = auth_client.get(_cost_url(execution.id))
        assert preserved_resp.status_code == status.HTTP_200_OK
        preserved_data = preserved_resp.json()
        _assert_contract_and_invariants(preserved_data)
        assert preserved_data["state"] == RunCostState.FINAL.value
        vapi_preserved = next(
            row for row in preserved_data["not_in_total"] if "Vapi" in row["item"]
        )
        assert (
            vapi_preserved["status"] == RunCostNotInTotalStatus.BILLED_BY_PROVIDER.value
        )
        assert vapi_preserved["amount"] == 0.45
        assert vapi_preserved["currency"] == "USD"
        assert any(
            "excluded due to infrastructure failure" in row["item"]
            for row in preserved_data["not_in_total"]
        )


@pytest.mark.django_db
def test_equal_timestamp_persisted_and_interleaved_usage_do_not_reuse_free_allowance(
    auth_client, organization, workspace
):
    from ee.usage.models.usage import PlanPricing, UsageEventLog

    PlanPricing.no_workspace_objects.filter(
        dimension="voice_sim_minutes",
        organization__isnull=True,
    ).delete()
    PlanPricing.no_workspace_objects.bulk_create(
        [
            PlanPricing(
                dimension="voice_sim_minutes",
                tier_start=Decimal("0"),
                tier_end=Decimal("60"),
                price_per_unit=Decimal("0"),
                display_unit="minutes",
                organization=None,
            ),
            PlanPricing(
                dimension="voice_sim_minutes",
                tier_start=Decimal("60"),
                tier_end=None,
                price_per_unit=Decimal("0.08"),
                display_unit="minutes",
                organization=None,
            ),
        ]
    )

    t0 = datetime(2026, 12, 4, 15, 0, 0, tzinfo=UTC)

    # Case 1: Same-run persisted 60-min free event + unpersisted 10-min event at the EXACT same timestamp t0.
    execution, job, attempt = _create_hosted_run(
        organization,
        workspace,
        connector=LiveAgentConnector.GITHUB.value,
        source_kind="github",
        job_state=HostedHarnessJob.State.COMPLETED,
        execution_status=TestExecution.ExecutionStatus.COMPLETED,
    )
    assert attempt is not None
    HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
        created_at=t0 - timedelta(minutes=1),
        expires_at=t0 + timedelta(hours=1),
    )
    attempt.refresh_from_db()

    exec_one, _, _ = _add_trial(execution, job, attempt, scenario_key="eq-same-1")
    exec_two, _, _ = _add_trial(execution, job, attempt, scenario_key="eq-same-2")
    persisted_rec_id = "eq-same-persisted"
    unpersisted_rec_id = "eq-same-unpersisted"
    # Deliberately place unpersisted record FIRST in usage_report to prove sorting puts persisted first.
    attempt.usage_report = {
        "schema_version": "futureagi.harness-usage.v1",
        "records": [
            _usage_record(
                action="voice_call",
                execution_key=exec_two.execution_key,
                amount=10.0,
                occurred_at=t0,
                record_id=unpersisted_rec_id,
            ),
            _usage_record(
                action="voice_call",
                execution_key=exec_one.execution_key,
                amount=60.0,
                occurred_at=t0,
                record_id=persisted_rec_id,
            ),
        ],
    }
    attempt.save(update_fields=["usage_report", "updated_at"])
    UsageEventLog.objects.create(
        event_id=uuid.uuid5(attempt.id, persisted_rec_id),
        organization=organization,
        workspace=workspace,
        event_type="voice_call",
        dimension="voice_sim_minutes",
        amount_raw=Decimal("60"),
        amount_display=Decimal("60"),
        period="2026-12",
        timestamp=t0,
        properties={
            "test_execution_id": str(execution.id),
            "harness_job_id": str(job.id),
        },
        status="success",
        cost_estimate=Decimal("0"),
    )
    HostedHarnessCleanupReceipt.no_workspace_objects.create(
        attempt=attempt,
        provider_ref="sbx-eq-same",
        verified_absent=True,
        details={"usage_sealed_at": (t0 + timedelta(minutes=2)).isoformat()},
    )

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        same_run_resp = auth_client.get(_cost_url(execution.id))
        assert same_run_resp.status_code == status.HTTP_200_OK
        same_run_data = same_run_resp.json()
        _assert_contract_and_invariants(same_run_data)
        assert same_run_data["state"] == RunCostState.FINAL.value
        # Persisted 60 min consumes the entire 60-min free tier -> unpersisted 10 min is 80 credits.
        assert same_run_data["credits_total"] == 80.0
        assert same_run_data["by_action"][0]["quantity"] == 70.0
        assert same_run_data["by_action"][0]["credits"] == 80.0

    # Case 2: Equal-timestamp other-run interleaving when PeriodUsageWindow has min_ts == max_ts == t0,
    # min_row_id = persisted_row_id, max_row_id = None.
    org_two = Organization.objects.create(
        name="Equal Timestamp Interleave Org",
        display_name="Equal Timestamp Interleave Org",
    )
    user_two = User.objects.create_user(
        email=f"eq-interleave-{uuid.uuid4().hex[:6]}@example.com",
        password="testpassword",
        organization=org_two,
    )
    ws_two = Workspace.objects.create(
        name="Eq Interleave WS", organization=org_two, created_by=user_two
    )
    exec_b, job_b, attempt_b = _create_hosted_run(
        org_two,
        ws_two,
        connector=LiveAgentConnector.GITHUB.value,
        source_kind="github",
        job_state=HostedHarnessJob.State.COMPLETED,
        execution_status=TestExecution.ExecutionStatus.COMPLETED,
    )
    assert attempt_b is not None
    HostedHarnessAttempt.no_workspace_objects.filter(id=attempt_b.id).update(
        created_at=t0 - timedelta(minutes=1),
        expires_at=t0 + timedelta(hours=1),
    )
    attempt_b.refresh_from_db()

    hb1, _, _ = _add_trial(exec_b, job_b, attempt_b, scenario_key="eq-other-1")
    hb2, _, _ = _add_trial(exec_b, job_b, attempt_b, scenario_key="eq-other-2")
    run_a_persisted_id = "eq-run-a-first"
    run_a_unpersisted_id = "eq-run-a-second"
    attempt_b.usage_report = {
        "schema_version": "futureagi.harness-usage.v1",
        "records": [
            _usage_record(
                action="voice_call",
                execution_key=hb1.execution_key,
                amount=10.0,
                occurred_at=t0,
                record_id=run_a_persisted_id,
            ),
            _usage_record(
                action="voice_call",
                execution_key=hb2.execution_key,
                amount=10.0,
                occurred_at=t0,
                record_id=run_a_unpersisted_id,
            ),
        ],
    }
    attempt_b.save(update_fields=["usage_report", "updated_at"])
    TestExecution.no_workspace_objects.filter(id=exec_b.id).update(created_at=t0)
    HostedHarnessJob.no_workspace_objects.filter(id=job_b.id).update(created_at=t0)
    exec_b.refresh_from_db()
    # Row 1 (smaller PK, Run A): 10 min at t0 (free, 0 -> 10).
    UsageEventLog.objects.create(
        event_id=uuid.uuid5(attempt_b.id, run_a_persisted_id),
        organization=org_two,
        workspace=ws_two,
        event_type="voice_call",
        dimension="voice_sim_minutes",
        amount_raw=Decimal("10"),
        amount_display=Decimal("10"),
        period="2026-12",
        timestamp=t0,
        properties={
            "test_execution_id": str(exec_b.id),
            "harness_job_id": str(job_b.id),
        },
        status="success",
        cost_estimate=Decimal("0"),
    )
    # Row 2 (larger PK, OTHER org run at the EXACT same timestamp t0): 60 min (10 -> 70).
    UsageEventLog.objects.create(
        event_id=uuid.uuid4(),
        organization=org_two,
        workspace=ws_two,
        event_type="voice_call",
        dimension="voice_sim_minutes",
        amount_raw=Decimal("60"),
        amount_display=Decimal("60"),
        period="2026-12",
        timestamp=t0,
        properties={
            "source": "rl_environment",
            "test_execution_id": str(uuid.uuid4()),
        },
        status="success",
        cost_estimate=Decimal("0.8000"),
    )
    HostedHarnessCleanupReceipt.no_workspace_objects.create(
        attempt=attempt_b,
        provider_ref="sbx-eq-interleave",
        verified_absent=True,
        details={"usage_sealed_at": (t0 + timedelta(minutes=2)).isoformat()},
    )

    # Unpersisted Run A event (10 min at t0, row_id=None) follows both Row 1 (10 min) and
    # interleaved Row 2 (60 min) -> org is at 70 min -> 10 min @ $0.08/min = 80 credits!
    interleaved_eq_payload = get_run_cost(exec_b)
    _assert_contract_and_invariants(interleaved_eq_payload)
    assert interleaved_eq_payload["state"] == RunCostState.FINAL.value
    assert interleaved_eq_payload["credits_total"] == 80.0
    assert interleaved_eq_payload["by_action"][0]["quantity"] == 20.0
    assert interleaved_eq_payload["by_action"][0]["credits"] == 80.0


@pytest.mark.django_db
def test_builder_turn_usage_reads_report_records_and_reconciles_ledger() -> None:
    from ee.usage.models.usage import PlanPricing, UsageEventLog

    organization = Organization.objects.create(
        name="Builder Turn Cost Org",
        display_name="Builder Turn Cost Org",
    )
    user = User.objects.create_user(
        email=f"builder-turn-{uuid.uuid4().hex[:6]}@example.com",
        password="testpassword",
        organization=organization,
    )
    workspace = Workspace.objects.create(
        name="Builder Turn WS",
        organization=organization,
        created_by=user,
    )
    PlanPricing.no_workspace_objects.filter(dimension="ai_credits").delete()
    PlanPricing.no_workspace_objects.create(
        dimension="ai_credits",
        tier_start=Decimal("0"),
        tier_end=None,
        price_per_unit=Decimal("0.01"),
        display_unit="credits",
        organization=organization,
    )

    execution, job, attempt = _create_hosted_run(
        organization,
        workspace,
        simulation_only=False,
        job_state=HostedHarnessJob.State.COMPLETED,
        execution_status=TestExecution.ExecutionStatus.COMPLETED,
    )
    assert attempt is not None
    conversation = HostedHarnessConversation.no_workspace_objects.create(
        job=job,
        organization=organization,
        workspace=workspace,
    )
    cmd_persisted = HostedHarnessConversationMessage.no_workspace_objects.create(
        conversation=conversation,
        sequence=1,
        role=HostedHarnessConversationMessage.Role.USER,
    )
    cmd_unpersisted = HostedHarnessConversationMessage.no_workspace_objects.create(
        conversation=conversation,
        sequence=2,
        role=HostedHarnessConversationMessage.Role.USER,
    )
    cmd_unpriced = HostedHarnessConversationMessage.no_workspace_objects.create(
        conversation=conversation,
        sequence=3,
        role=HostedHarnessConversationMessage.Role.USER,
    )
    occurred_at = datetime(2026, 12, 4, 15, 0, tzinfo=UTC)
    HostedHarnessBuilderTurnUsage.no_workspace_objects.create(
        job=job,
        organization=organization,
        workspace=workspace,
        command_message=cmd_persisted,
        outcome="completed",
        usage={"tokens_in": 1000, "tokens_out": 500},
        report={
            "schema_version": "futureagi.harness-authoring-usage.v1",
            "records": [{"stage": "builder_turn", "credits": 8.0}],
        },
    )
    HostedHarnessBuilderTurnUsage.no_workspace_objects.create(
        job=job,
        organization=organization,
        workspace=workspace,
        command_message=cmd_unpersisted,
        outcome="completed",
        usage={"tokens_in": 2000, "tokens_out": 500},
        report={
            "schema_version": "futureagi.harness-authoring-usage.v1",
            "records": [{"stage": "builder_turn", "credits": 12.5}],
        },
    )
    HostedHarnessBuilderTurnUsage.no_workspace_objects.create(
        job=job,
        organization=organization,
        workspace=workspace,
        command_message=cmd_unpriced,
        outcome="completed",
        usage={},
        report=None,
    )
    UsageEventLog.objects.create(
        event_id=uuid.uuid5(cmd_persisted.id, "authoring:builder_turn"),
        organization=organization,
        workspace=workspace,
        event_type="harness_authoring",
        dimension="ai_credits",
        amount_raw=Decimal("8.0"),
        amount_display=Decimal("8.0"),
        period="2026-12",
        timestamp=occurred_at,
        properties={
            "source": "rl_environment",
            "test_execution_id": str(execution.id),
            "harness_job_id": str(job.id),
            "command_message_id": str(cmd_persisted.id),
            "authoring_stage": "builder_turn",
        },
        status="success",
        cost_estimate=Decimal("0.0800"),
    )
    HostedHarnessCleanupReceipt.no_workspace_objects.create(
        attempt=attempt,
        provider_ref="sbx-builder-turn",
        verified_absent=True,
        details={"usage_sealed_at": (occurred_at + timedelta(minutes=1)).isoformat()},
    )

    payload = get_run_cost(execution)
    _assert_contract_and_invariants(payload)
    assert payload["state"] == RunCostState.FINAL.value
    assert payload["credits_total"] == pytest.approx(20.5)
    assert len(payload["by_action"]) == 1
    assert payload["by_action"][0]["quantity"] == 2.0
    assert payload["by_action"][0]["credits"] == pytest.approx(20.5)


@pytest.mark.django_db
def test_external_provider_cost_copy_omits_sandbox_cleanup(organization, workspace):
    t0 = timezone.now().replace(microsecond=0)
    execution, job, attempt = _create_hosted_run(
        organization,
        workspace,
        connector=LiveAgentConnector.VAPI.value,
        source_kind="remote",
        job_state=HostedHarnessJob.State.COMPLETED,
        execution_status=TestExecution.ExecutionStatus.COMPLETED,
    )
    assert attempt is not None
    cleanup = HostedHarnessCleanupReceipt.no_workspace_objects.create(
        attempt=attempt,
        provider_ref="vapi-attempt-1",
        verified_absent=True,
        details={},
    )
    unsealed = get_run_cost(execution)
    assert unsealed["state"] == RunCostState.PROVISIONAL.value
    assert "sandbox" not in (unsealed["final_reason"] or "").lower()
    assert "usage seal" in (unsealed["final_reason"] or "").lower()

    cleanup.details = {"usage_sealed_at": (t0 + timedelta(minutes=1)).isoformat()}
    cleanup.save(update_fields=["details", "updated_at"])
    sealed = get_run_cost(execution)
    assert sealed["state"] == RunCostState.FINAL.value
    assert "sandbox" not in (sealed["final_reason"] or "").lower()
    assert "sealed" in (sealed["final_reason"] or "").lower()


@pytest.mark.django_db
def test_usage_ledger_query_applies_timestamp_gte_bound(organization, workspace):
    """usage_ledger_entries_for_run and get_run_cost bound UsageEventLog by timestamp__gte."""
    from ee.usage.models.usage import UsageEventLog
    from simulate import ee_boundary

    execution, job, _attempt = _create_hosted_run(
        organization,
        workspace,
        job_state=HostedHarnessJob.State.COMPLETED,
        execution_status=TestExecution.ExecutionStatus.COMPLETED,
    )
    run_created_at = timezone.now().replace(microsecond=0)
    TestExecution.no_workspace_objects.filter(id=execution.id).update(
        created_at=run_created_at
    )
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        created_at=run_created_at
    )
    execution.refresh_from_db()

    stale_event_id = uuid.uuid4()
    fresh_event_id = uuid.uuid4()
    UsageEventLog.objects.create(
        event_id=stale_event_id,
        organization=organization,
        workspace=workspace,
        event_type="jev_evaluator",
        dimension="ai_credits",
        amount_raw=Decimal("10"),
        amount_display=Decimal("10"),
        period=run_created_at.strftime("%Y-%m"),
        timestamp=run_created_at - timedelta(days=2),
        properties={"test_execution_id": str(execution.id)},
        status="success",
        cost_estimate=Decimal("0.1000"),
    )
    UsageEventLog.objects.create(
        event_id=fresh_event_id,
        organization=organization,
        workspace=workspace,
        event_type="jev_evaluator",
        dimension="ai_credits",
        amount_raw=Decimal("4"),
        amount_display=Decimal("4"),
        period=run_created_at.strftime("%Y-%m"),
        timestamp=run_created_at + timedelta(seconds=5),
        properties={"test_execution_id": str(execution.id)},
        status="success",
        cost_estimate=Decimal("0.0400"),
    )

    entries = ee_boundary.usage_ledger_entries_for_run(
        organization.id,
        test_execution_id=execution.id,
        harness_job_id=job.id,
        since=run_created_at,
    )
    assert [entry.event_id for entry in entries] == [str(fresh_event_id)]

    with patch(
        "simulate.ee_boundary.usage_ledger_entries_for_run",
        wraps=ee_boundary.usage_ledger_entries_for_run,
    ) as spy_ledger:
        get_run_cost(execution)

    spy_ledger.assert_called_once()
    assert spy_ledger.call_args.kwargs["since"] == run_created_at
