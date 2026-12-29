"""Comprehensive tests for per-run simulation credit limits, estimates, and run cost."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from django.db import OperationalError
from django.utils import timezone

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrganizationRoles, User
from accounts.models.workspace import WorkspaceMembership
from conftest import WorkspaceAwareAPIClient
from simulate.models import (
    AgentDefinition,
    CallExecution,
    HostedHarnessAttempt,
    HostedHarnessCleanupReceipt,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    RunTest,
    Scenarios,
    SimulationRunPolicy,
    TestExecution,
)
from simulate.selectors.run_cost import (
    UNCOUNTED_ITEMS,
    estimate_run,
    run_cost_detail,
    run_cost_summary,
)
from simulate.selectors.run_resume import Resumable, check_resume, resume_state
from simulate.services import harness_usage
from simulate.services.hosted_harness import (
    HostedHarnessError,
    create_hosted_job,
    create_selected_harness_run,
    provision_scenarios,
    record_cleanup,
    register_attempt,
    rerun_calls_in_run,
    resume_run,
)
from simulate.services.regrade_snapshot import GRADING_SNAPSHOT_KEY
from simulate.services.scoring_status import settle_run
from simulate.tasks.hosted_harness_usage import seal_hosted_harness_usage
from simulate.temporal.activities.small import check_call_balance
from simulate.temporal.types.activities import CheckBalanceInput
from simulate.tests.test_harness_provider import _v1_payload
from simulate.tests.test_rerun_calls_in_run import (
    BASE_URL,
    _finish,
    _persona,
)
from simulate.tests.test_run_resume import _failure, _result
from simulate.utils.test_execution_utils import accrue_run_eval_cost
from tfc.constants.levels import Level

pytestmark = pytest.mark.django_db


@pytest.fixture
def finished_run(user, workspace, settings):
    """A Run of two calls, both finished and graded, its first attempt cleaned up."""
    settings.HARNESS_PUBLIC_BASE_URL = BASE_URL
    environment, _ = create_hosted_job(
        user.organization,
        _v1_payload(scenario_count=2),
        idempotency_key=f"environment-{uuid4()}",
        workspace=workspace,
    )
    authoring = register_attempt(environment.id, endpoint_base_url=BASE_URL).attempt
    provision_scenarios(
        authoring,
        {
            "operation": "provision",
            "name": "Re-run suite",
            "modality": "text",
            "personas": [_persona("scenario-a"), _persona("scenario-b")],
        },
    )
    environment.refresh_from_db()
    payload = dict(environment.payload)
    payload["metadata"] = {
        **(payload.get("metadata") or {}),
        "authoring_object_key": "harness/environments/authored.tar.gz",
    }
    environment.payload = payload
    environment.state = HostedHarnessJob.State.COMPLETED
    environment.current_stage = "completed"
    environment.save(update_fields=["payload", "state", "current_stage", "updated_at"])

    run, _ = create_selected_harness_run(
        environment,
        scenario_keys=["scenario-a", "scenario-b"],
        trials=1,
        idempotency_key=f"run-{uuid4()}",
        apply_policy=False,
    )
    first = register_attempt(run.id, endpoint_base_url=BASE_URL).attempt
    for call in CallExecution.no_workspace_objects.filter(
        test_execution_id=run.test_execution_id
    ):
        call.status = CallExecution.CallStatus.COMPLETED
        call.completed_at = timezone.now()
        call.call_metadata = {**(call.call_metadata or {}), "eval_completed": True}
        call.save(update_fields=["status", "completed_at", "call_metadata"])
    _finish(first, "completed", "sandbox-1")
    TestExecution.no_workspace_objects.filter(id=run.test_execution_id).update(
        status=TestExecution.ExecutionStatus.COMPLETED
    )
    run.refresh_from_db()
    return run


@pytest.fixture
def calls(finished_run):
    chosen, other = CallExecution.no_workspace_objects.filter(
        test_execution_id=finished_run.test_execution_id
    ).order_by("call_metadata__harness_scenario_key")
    return chosen, other


@pytest.fixture
def workflow():
    with (
        patch(
            "simulate.temporal.client.hosted_harness_gateway_workflow_running",
            return_value=False,
        ) as running,
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start,
    ):
        yield running, start


def _tiers(
    *,
    text_usd: Decimal = Decimal("0.000002"),
    voice_usd: Decimal = Decimal("0.08"),
):
    from ee.usage.schemas.billing_config import PricingTier

    return {
        "text_sim_tokens": [
            PricingTier(up_to=1_000_000, price_per_unit=Decimal(0)),
            PricingTier(up_to=None, price_per_unit=text_usd),
        ],
        "voice_sim_minutes": [
            PricingTier(up_to=100, price_per_unit=Decimal(0)),
            PricingTier(up_to=None, price_per_unit=voice_usd),
        ],
    }


@pytest.fixture
def cloud_billing(monkeypatch):
    """Enable cloud list-rate pricing backed by BillingConfig (no hardcoded bypass).

    With the Cloud V2 billing package, dimension_unit_usd prices from the V2
    catalog before BillingConfig. These tests set their own rates, so the
    catalog lookup is left out and the stubbed tiers below are the price.
    """
    from ee.usage.services.config import BillingConfig

    tiers = _tiers()
    monkeypatch.setattr(
        harness_usage, "_v2_dimension_unit_usd", lambda dimension, org_id=None: None
    )
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(harness_usage, "is_cloud_billing_active", lambda: True)
    monkeypatch.setattr(
        "simulate.selectors.run_cost.is_cloud_billing_active", lambda: True
    )
    monkeypatch.setattr(
        "simulate.views.run_policy.is_cloud_billing_active", lambda: True
    )
    monkeypatch.setattr(
        "simulate.services.native_run_budget.is_cloud_billing_active", lambda: True
    )
    monkeypatch.setattr(
        BillingConfig, "get_pricing_tiers", lambda self, key: tiers.get(key, [])
    )
    return tiers


@pytest.fixture
def oss_billing(monkeypatch):
    """Simulate OSS / self-hosted deployment with cloud billing disabled."""
    monkeypatch.setattr(harness_usage, "is_oss", lambda: True)
    monkeypatch.setattr(harness_usage, "is_cloud_billing_active", lambda: False)
    monkeypatch.setattr(
        "simulate.selectors.run_cost.is_cloud_billing_active", lambda: False
    )
    monkeypatch.setattr(
        "simulate.views.run_policy.is_cloud_billing_active", lambda: False
    )
    monkeypatch.setattr(
        "simulate.services.native_run_budget.is_cloud_billing_active", lambda: False
    )


def _usage_record(
    *,
    action: str = "text_call",
    scenario_key: str = "scenario-a",
    amount: float = 100_000,
    outcome: str = "completed",
    failure_domain: str | None = None,
    funding: str = "platform",
) -> dict:
    rec = {
        "id": str(uuid4()),
        "action": action,
        "scenario_key": scenario_key,
        "amount": amount,
        "funding": funding,
        "occurred_at": datetime.now(UTC).isoformat(),
        "outcome": outcome,
    }
    if failure_domain is not None:
        rec["failure_domain"] = failure_domain
    return rec


def _usage_report(records: list[dict]) -> dict:
    return {
        "schema_version": "futureagi.harness-usage.v1",
        "operation": "report",
        "records": records,
    }


def _env_with_scenarios(
    user, workspace, settings, *, keys: list[str] | None = None, modality: str = "text"
) -> HostedHarnessJob:
    settings.HARNESS_PUBLIC_BASE_URL = BASE_URL
    scenario_keys = keys or ["scenario-a", "scenario-b"]
    env, _ = create_hosted_job(
        user.organization,
        _v1_payload(scenario_count=len(scenario_keys)),
        idempotency_key=f"env-{uuid4()}",
        workspace=workspace,
    )
    authoring = register_attempt(env.id, endpoint_base_url=BASE_URL).attempt
    provision_scenarios(
        authoring,
        {
            "operation": "provision",
            "name": "Budget Suite",
            "modality": modality,
            "personas": [_persona(k) for k in scenario_keys],
        },
    )
    env.refresh_from_db()
    payload = dict(env.payload)
    payload["metadata"] = {
        **(payload.get("metadata") or {}),
        "authoring_object_key": "harness/environments/authored.tar.gz",
    }
    env.payload = payload
    env.state = HostedHarnessJob.State.COMPLETED
    env.current_stage = "completed"
    env.save(update_fields=["payload", "state", "current_stage", "updated_at"])
    return env


def _set_org_check_allowed(monkeypatch, *, allowed: bool = True, error_code: str = ""):
    from ee.usage.schemas.events import CheckResult
    from ee.usage.services import metering

    def _fake_check(org_id, event_type, **kwargs):
        return CheckResult(
            allowed=allowed,
            dimension="text_sim_tokens",
            current_usage=0,
            limit=100,
            error_code=error_code,
            message=f"Denied: {error_code}" if error_code else "",
        )

    monkeypatch.setattr(metering, "check_usage", _fake_check)


def _make_member_client(organization, workspace, *, level: int, org_role: str):
    member = User.objects.create_user(
        email=f"member-{uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Workspace Member",
        organization=organization,
        organization_role=org_role,
    )
    org_membership = OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=organization,
        role=org_role,
        level=level if level >= Level.ADMIN else Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=member,
        workspace=workspace,
        role="Workspace Admin" if level >= Level.WORKSPACE_ADMIN else "Member",
        level=level,
        is_active=True,
        organization_membership=org_membership,
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=member)
    client.set_workspace(workspace)
    return client, member


# ---------------------------------------------------------------------------
# 1. Derived spend (R1) and funding invariant
# ---------------------------------------------------------------------------


class TestDerivedSpendAndFunding:
    def test_provisional_sim_usage_skips_zero_and_platform_failures_and_sums_attempts(
        self, finished_run, cloud_billing
    ):
        attempt1 = finished_run.attempts.order_by("attempt_number").first()
        attempt1.usage_report = _usage_report(
            [
                _usage_record(action="text_call", amount=100_000),
                _usage_record(action="text_call", amount=0),
                _usage_record(
                    action="text_call",
                    amount=500_000,
                    outcome="errored",
                    failure_domain="infrastructure",
                ),
                _usage_record(
                    action="text_call",
                    amount=500_000,
                    outcome="errored",
                    failure_domain="connectivity",
                ),
                _usage_record(
                    action="text_call",
                    amount=500_000,
                    outcome="errored",
                    failure_domain="platform_sync",
                ),
            ]
        )
        attempt1.save(update_fields=["usage_report"])

        attempt2 = HostedHarnessAttempt.no_workspace_objects.create(
            job=finished_run,
            attempt_number=2,
            expires_at=timezone.now() + timedelta(hours=1),
            usage_report=_usage_report(
                [
                    _usage_record(action="text_call", amount=150_000),
                    _usage_record(action="voice_call", amount=2.5),
                ]
            ),
        )
        assert attempt2.attempt_number == 2

        usage = harness_usage.provisional_sim_usage(finished_run)
        assert usage["text_sim_tokens"] == Decimal("250000")
        assert usage["voice_sim_minutes"] == Decimal("2.5")

        usd, _ = harness_usage.provisional_sim_usd(finished_run)
        # 250,000 * $0.000002 ($0.50) + 2.5 * $0.08 ($0.20) = $0.7000
        assert usd == Decimal("0.7000")

    def test_record_harness_usage_succeeds_when_billing_config_raises(
        self, finished_run, monkeypatch
    ):
        from ee.usage.services.config import BillingConfig

        monkeypatch.setattr(harness_usage, "is_oss", lambda: False)

        def _boom():
            raise RuntimeError("billing config unreadable")

        monkeypatch.setattr(BillingConfig, "get", staticmethod(_boom))
        attempt = finished_run.attempts.order_by("attempt_number").first()
        records = [_usage_record(action="text_call", amount=50_000)]

        harness_usage.record_harness_usage(attempt, _usage_report(records))
        attempt.refresh_from_db()
        assert len(attempt.usage_report["records"]) == 1

    def test_alk_simulator_funding_stays_platform(self):
        from pathlib import Path

        gateway_path = (
            Path(__file__).resolve().parents[1]
            / "services"
            / "hosted_harness_gateway.py"
        )
        assert (
            'simulator_env["ALK_SIMULATOR_FUNDING"] = "platform"'
            in gateway_path.read_text()
        )


# ---------------------------------------------------------------------------
# 2. Per-call gate + Option A pending-eval projection + error handling
# ---------------------------------------------------------------------------


class TestUsageGateAndOptionAHold:
    def test_gate_allows_below_limit_and_refuses_at_limit(
        self, finished_run, cloud_billing, monkeypatch
    ):
        _set_org_check_allowed(monkeypatch, allowed=True)
        attempt = finished_run.attempts.order_by("attempt_number").first()
        finished_run.max_credits = 50
        finished_run.save(update_fields=["max_credits"])

        # 10M tokens = $20.00 = 20 credits < 50 (1 credit = $1, OME-1975) -> allowed
        attempt.usage_report = _usage_report([_usage_record(amount=10_000_000)])
        attempt.save(update_fields=["usage_report"])
        res = harness_usage.check_harness_usage(attempt, "text_call")
        assert res["allowed"] is True

        # 25M tokens = $50.00 = 50 credits >= 50 -> refused with RUN_CREDIT_LIMIT
        attempt.usage_report = _usage_report([_usage_record(amount=25_000_000)])
        attempt.save(update_fields=["usage_report"])
        denied = harness_usage.check_harness_usage(attempt, "text_call")
        assert denied["allowed"] is False
        assert denied["error_code"] == "RUN_CREDIT_LIMIT"
        assert denied["limit"] == 50

        finished_run.refresh_from_db()
        assert finished_run.limit_reached_at is not None
        assert (
            finished_run.payload["metadata"]["usage_limit"]["error_code"]
            == "RUN_CREDIT_LIMIT"
        )

    def test_gate_option_a_pending_eval_hold_refuses_early_and_drops_when_settled(
        self, finished_run, calls, cloud_billing, monkeypatch, settings
    ):
        _set_org_check_allowed(monkeypatch, allowed=True)
        settings.AGENT_FIX_WORST_CASE_USD_PER_EVAL = (
            "50.00"  # 50 credits/eval (1 credit = $1, OME-1975)
        )
        # Mock 1 runnable eval config on this run_test.
        monkeypatch.setattr(
            "simulate.services.harness_evals.runnable_eval_config_ids",
            lambda _rt_id: [uuid4()],
        )
        attempt = finished_run.attempts.order_by("attempt_number").first()
        finished_run.max_credits = 100
        finished_run.save(update_fields=["max_credits"])
        call_a, call_b = calls

        # 0 finished calls pending -> hold = 1 (asking call) * 50 = 50 < 100 -> allowed.
        res_initial = harness_usage.check_harness_usage(attempt, "text_call")
        assert res_initial["allowed"] is True

        # Call A finishes with a billable receipt, eval_completed=False ->
        # pending = 1 (call A) + 1 (asking call) = 2 -> hold = 100 >= 100 -> refused!
        call_a.call_metadata = {**(call_a.call_metadata or {}), "eval_completed": False}
        call_a.status = CallExecution.CallStatus.COMPLETED
        call_a.save(update_fields=["call_metadata", "status"])
        _result(finished_run, call_a)

        res_pending = harness_usage.check_harness_usage(attempt, "text_call")
        assert res_pending["allowed"] is False
        assert res_pending["error_code"] == "RUN_CREDIT_LIMIT"

        # Failed/cancelled calls never dispatch evals, so they must NOT hold credits.
        call_b.call_metadata = {**(call_b.call_metadata or {}), "eval_completed": False}
        call_b.status = CallExecution.CallStatus.FAILED
        call_b.save(update_fields=["call_metadata", "status"])
        _result(finished_run, call_b, status="errored")

        # Mark call A eval_completed=True and clear limit_reached_at ->
        # pending = 0 + 1 (asking call) = 1 -> hold = 50 < 100 -> allowed again!
        call_a.call_metadata["eval_completed"] = True
        call_a.save(update_fields=["call_metadata"])
        finished_run.limit_reached_at = None
        finished_run.save(update_fields=["limit_reached_at"])

        res_after_eval = harness_usage.check_harness_usage(attempt, "text_call")
        assert res_after_eval["allowed"] is True

    def test_gate_preserves_org_refusal_error_code(
        self, finished_run, cloud_billing, monkeypatch
    ):
        _set_org_check_allowed(monkeypatch, allowed=False, error_code="FREE_TIER_LIMIT")
        attempt = finished_run.attempts.order_by("attempt_number").first()
        finished_run.max_credits = 500
        finished_run.save(update_fields=["max_credits"])

        denied = harness_usage.check_harness_usage(attempt, "text_call")
        assert denied["allowed"] is False
        assert denied["error_code"] == "FREE_TIER_LIMIT"
        finished_run.refresh_from_db()
        assert finished_run.limit_reached_at is None
        assert (
            finished_run.payload["metadata"]["usage_limit"]["error_code"]
            == "FREE_TIER_LIMIT"
        )

    def test_gate_returns_402_usage_check_failed_when_pricing_unreadable(
        self, finished_run, cloud_billing, monkeypatch
    ):
        from ee.usage.services.config import BillingConfig

        _set_org_check_allowed(monkeypatch, allowed=True)
        monkeypatch.setattr(
            BillingConfig,
            "get",
            staticmethod(lambda: (_ for _ in ()).throw(RuntimeError("config broken"))),
        )
        attempt = finished_run.attempts.order_by("attempt_number").first()
        finished_run.max_credits = 100
        finished_run.save(update_fields=["max_credits"])

        denied = harness_usage.check_harness_usage(attempt, "text_call")
        assert denied["allowed"] is False
        assert denied["error_code"] == "usage_check_failed"


# ---------------------------------------------------------------------------
# 3. Eval accrual + late-usage adjustment (Q5) + tool-call judge
# ---------------------------------------------------------------------------


class TestEvalAccrualAndLateUsage:
    def test_accrue_run_eval_cost_updates_ordinary_run_and_late_eval_stamps_adjusted(
        self, finished_run
    ):
        accrue_run_eval_cost(finished_run.test_execution_id, Decimal("12.5"))
        finished_run.refresh_from_db()
        assert finished_run.fix_eval_cost_usd == Decimal("0.1250")
        assert finished_run.cost_adjusted_at is None

        now = timezone.now()
        HostedHarnessJob.no_workspace_objects.filter(id=finished_run.id).update(
            fix_cost_usd=Decimal("0.5000"),
            final_usd=Decimal("0.6250"),
            cost_final_at=now,
        )

        # Late eval arrives after finalization -> increments fix_eval_cost_usd,
        # stamps cost_adjusted_at, leaves final_usd intact.
        accrue_run_eval_cost(finished_run.test_execution_id, 25)
        finished_run.refresh_from_db()
        assert finished_run.fix_eval_cost_usd == Decimal("0.3750")
        assert finished_run.final_usd == Decimal("0.6250")
        assert finished_run.cost_adjusted_at is not None

    def test_tool_call_judge_accrues_into_run_eval_cost(
        self, finished_run, calls, cloud_billing, monkeypatch
    ):
        from simulate.services.test_executor import TestExecutor
        from tfc.constants.api_calls import APICallStatusChoices

        call_a, _ = calls
        call_a.simulation_call_type = CallExecution.SimulationCallType.TEXT
        call_a.save(update_fields=["simulation_call_type"])
        run_test = finished_run.test_execution.run_test
        run_test.enable_tool_evaluation = True
        run_test.save(update_fields=["enable_tool_evaluation"])

        fake_agent = MagicMock()
        fake_agent.llm = SimpleNamespace(
            model_name="gemini-2.5-flash", cost={"total_cost": 0.125}
        )
        fake_agent._get_chat_data_from_database.return_value = {
            "conversation_context": "hi"
        }
        fake_agent._extract_tool_calls.return_value = [
            {"tool_name": "lookup_order", "tool_call_id": "tc-1"}
        ]
        fake_agent._evaluate_single_tool_call.return_value = {
            "result": "Passed",
            "summary": "ok",
        }
        monkeypatch.setattr(
            "simulate.services.test_executor.ToolEvalAgent", lambda: fake_agent
        )
        monkeypatch.setattr(
            "simulate.services.test_executor.log_and_deduct_cost_for_api_request",
            lambda **_kw: SimpleNamespace(status=APICallStatusChoices.PROCESSING.value),
        )
        monkeypatch.setattr(
            "ee.usage.services.config.BillingConfig.calculate_ai_credits",
            lambda _self, _usd: 15.0,
            raising=False,
        )

        executor = TestExecutor.__new__(TestExecutor)
        executor._run_tool_evaluation(call_a, finished_run.test_execution)

        finished_run.refresh_from_db()
        assert finished_run.fix_eval_cost_usd == Decimal("0.1500")


# ---------------------------------------------------------------------------
# 4. All 8 creators + workspace policy + idempotency (R3)
# ---------------------------------------------------------------------------


class TestCreatorsPolicyAndIdempotency:
    def test_run_action_applies_policy_and_validates_ceiling_and_idempotency(
        self, auth_client, user, workspace, settings, cloud_billing, workflow
    ):
        env = _env_with_scenarios(user, workspace, settings)
        SimulationRunPolicy.no_workspace_objects.create(
            organization=user.organization,
            workspace=workspace,
            max_run_credits=500,
            updated_by=user,
        )

        # Over policy -> 422 run_limit_over_policy with max_allowed
        over = auth_client.post(
            f"/simulate/api/harness-environments/{env.id}/run/",
            {"scenario_ids": ["scenario-a"], "max_credits": 600},
            format="json",
            HTTP_IDEMPOTENCY_KEY="k-over",
        )
        assert over.status_code == 422, over.content
        assert over.json()["error"] == "run_limit_over_policy"
        assert over.json()["max_allowed"] == 500

        # Omitted max_credits -> defaults to policy 500
        defaulted = auth_client.post(
            f"/simulate/api/harness-environments/{env.id}/run/",
            {"scenario_ids": ["scenario-a"]},
            format="json",
            HTTP_IDEMPOTENCY_KEY="k-default",
        )
        assert defaulted.status_code == 202, defaulted.content
        assert defaulted.json()["max_credits"] == 500
        first_job_id = defaulted.json()["job_id"]

        # Lowering workspace policy between retries of the SAME key (with omitted
        # max_credits) must replay the original run instead of returning 409!
        SimulationRunPolicy.no_workspace_objects.filter(workspace=workspace).update(
            max_run_credits=250
        )
        replay = auth_client.post(
            f"/simulate/api/harness-environments/{env.id}/run/",
            {"scenario_ids": ["scenario-a"]},
            format="json",
            HTTP_IDEMPOTENCY_KEY="k-default",
        )
        assert replay.status_code == 202, replay.content
        assert replay.json()["job_id"] == first_job_id

        # Same key with a DIFFERENT explicit max_credits -> 409 conflict
        conflict = auth_client.post(
            f"/simulate/api/harness-environments/{env.id}/run/",
            {"scenario_ids": ["scenario-a"], "max_credits": 200},
            format="json",
            HTTP_IDEMPOTENCY_KEY="k-default",
        )
        assert conflict.status_code == 409

        # Explicit max_credits below policy -> accepted and stored
        explicit = auth_client.post(
            f"/simulate/api/harness-environments/{env.id}/run/",
            {"scenario_ids": ["scenario-a"], "max_credits": 150},
            format="json",
            HTTP_IDEMPOTENCY_KEY="k-explicit",
        )
        assert explicit.status_code == 202, explicit.content
        assert explicit.json()["max_credits"] == 150
        child = HostedHarnessJob.no_workspace_objects.get(id=explicit.json()["job_id"])
        assert child.max_credits == 150

    def test_legacy_cent_echo_of_policy_resolves_to_policy(
        self, user, workspace, cloud_billing
    ):
        """A "Run from code" snippet copied before Billing V2 inlined the workspace
        maximum in $0.01 credits: exactly 100x the $1.00 ceiling means the ceiling."""
        policy = SimulationRunPolicy.no_workspace_objects.create(
            organization=user.organization,
            workspace=workspace,
            max_run_credits=15,
            updated_by=user,
        )
        for requested in (1500, Decimal("1500.00")):
            for voice in (False, True):
                resolved = harness_usage.resolve_run_limit(
                    workspace.id, requested, apply_policy=True, voice=voice
                )
                assert resolved == Decimal("15")

        # Any other over-ceiling limit is still refused.
        for requested in (16, 1499, 1501, 1600, 150):
            with pytest.raises(HostedHarnessError) as exc_info:
                harness_usage.resolve_run_limit(
                    workspace.id, requested, apply_policy=True, voice=False
                )
            assert exc_info.value.code == "run_limit_over_policy"

        # Limits at or below the ceiling and runs without a policy are unchanged.
        within = harness_usage.resolve_run_limit(
            workspace.id, 10, apply_policy=True, voice=False
        )
        assert within == 10
        unpoliced = harness_usage.resolve_run_limit(
            workspace.id, 1500, apply_policy=False, voice=False
        )
        assert unpoliced == 1500

        # A policy row the cap migrator has not reached reads as the same ceiling.
        SimulationRunPolicy.no_workspace_objects.filter(id=policy.id).update(
            max_run_credits=1500, credit_unit_migrated=False
        )
        unmigrated = harness_usage.resolve_run_limit(
            workspace.id, 1500, apply_policy=True, voice=False
        )
        assert unmigrated == Decimal("15")
        with pytest.raises(HostedHarnessError) as exc_info:
            harness_usage.resolve_run_limit(
                workspace.id, 1600, apply_policy=True, voice=False
            )
        assert exc_info.value.code == "run_limit_over_policy"

    def test_copied_legacy_snippet_runs_at_the_workspace_maximum(
        self, auth_client, user, workspace, settings, cloud_billing, workflow
    ):
        env = _env_with_scenarios(user, workspace, settings)
        SimulationRunPolicy.no_workspace_objects.create(
            organization=user.organization,
            workspace=workspace,
            max_run_credits=500,
            updated_by=user,
        )

        legacy = auth_client.post(
            f"/simulate/api/harness-environments/{env.id}/run/",
            {"scenario_ids": ["scenario-a"], "max_credits": 50000},
            format="json",
            HTTP_IDEMPOTENCY_KEY="k-legacy-snippet",
        )
        assert legacy.status_code == 202, legacy.content
        assert legacy.json()["max_credits"] == 500
        job = HostedHarnessJob.no_workspace_objects.get(id=legacy.json()["job_id"])
        assert job.max_credits == 500

        over = auth_client.post(
            f"/simulate/api/harness-environments/{env.id}/run/",
            {"scenario_ids": ["scenario-a"], "max_credits": 49999},
            format="json",
            HTTP_IDEMPOTENCY_KEY="k-legacy-over",
        )
        assert over.status_code == 422, over.content
        assert over.json()["error"] == "run_limit_over_policy"

    def test_unpriced_dimension_refuses_limited_run_but_allows_unlimited(
        self, user, workspace, settings, cloud_billing
    ):
        env = _env_with_scenarios(user, workspace, settings)
        cloud_billing["text_sim_tokens"] = []

        # Unlimited run with no workspace policy still starts.
        unlimited, _ = create_selected_harness_run(
            env,
            scenario_keys=["scenario-a"],
            trials=1,
            idempotency_key="unpriced-unlimited",
            apply_policy=True,
        )
        assert unlimited.max_credits is None

        # Limited run fails closed with 422 run_limit_unpriced.
        with pytest.raises(HostedHarnessError) as exc_info:
            create_selected_harness_run(
                env,
                scenario_keys=["scenario-a"],
                trials=1,
                idempotency_key="unpriced-limited",
                max_credits=100,
                apply_policy=True,
            )
        assert exc_info.value.code == "run_limit_unpriced"
        assert exc_info.value.status_code == 422

    def test_limited_run_is_refused_when_its_price_cannot_be_read(
        self, user, workspace, settings, cloud_billing, monkeypatch
    ):
        """The price is there, billing just does not answer: another try can work."""

        def unavailable(_dimension, org_id=None):
            raise OperationalError("billing database unavailable")

        monkeypatch.setattr(harness_usage, "_v2_dimension_unit_usd", unavailable)

        with pytest.raises(HostedHarnessError) as exc_info:
            create_selected_harness_run(
                _env_with_scenarios(user, workspace, settings),
                scenario_keys=["scenario-a"],
                trials=1,
                idempotency_key="price-unread",
                max_credits=100,
                apply_policy=True,
            )

        assert exc_info.value.code == "usage_check_failed"
        assert exc_info.value.status_code == 422

    def test_rerun_saved_inherits_and_clamps_to_lowered_policy(
        self, user, workspace, settings, cloud_billing, workflow
    ):
        from simulate.services.harness_provider import get_harness_provider

        env = _env_with_scenarios(user, workspace, settings)
        SimulationRunPolicy.no_workspace_objects.create(
            organization=user.organization,
            workspace=workspace,
            max_run_credits=500,
            updated_by=user,
        )
        orig, _ = create_selected_harness_run(
            env,
            scenario_keys=["scenario-a"],
            trials=1,
            idempotency_key="orig-run",
            max_credits=400,
            apply_policy=True,
        )
        assert orig.max_credits == 400
        HostedHarnessJob.no_workspace_objects.filter(id=orig.id).update(
            state=HostedHarnessJob.State.COMPLETED,
            current_stage="completed",
        )

        # Lower policy to 200 -> Run again clamps 400 down to 200.
        SimulationRunPolicy.no_workspace_objects.filter(workspace=workspace).update(
            max_run_credits=200
        )
        queued = get_harness_provider().rerun_saved(
            str(orig.id),
            organization=user.organization,
            workspace=workspace,
            environment_values={},
        )
        new_job = HostedHarnessJob.no_workspace_objects.get(id=queued["job"]["job_id"])
        assert new_job.max_credits == 200

    def test_apply_policy_false_ignores_workspace_policy(
        self, user, workspace, settings, cloud_billing
    ):
        env = _env_with_scenarios(user, workspace, settings)
        SimulationRunPolicy.no_workspace_objects.create(
            organization=user.organization,
            workspace=workspace,
            max_run_credits=100,
            updated_by=user,
        )
        # Adaptation / check / verify runs pass apply_policy=False -> ignore policy.
        ignored, _ = create_selected_harness_run(
            env,
            scenario_keys=["scenario-a"],
            trials=1,
            idempotency_key="ignore-policy",
            apply_policy=False,
        )
        assert ignored.max_credits is None

    def test_all_non_policy_and_policy_creator_call_sites_explicit(self):
        """Static guard: every create_selected_harness_run call passes apply_policy explicitly."""
        from pathlib import Path

        services_dir = Path(__file__).resolve().parents[1] / "services"
        expected = {
            "harness_provider.py": "apply_policy=True",
            "hosted_harness_conversation.py": "apply_policy=True",
            "agent_fix_issue.py": "apply_policy=True",
            "run_groups.py": "apply_policy=True",
            "harness_releases.py": "apply_policy=False",
            "agent_fix_engine.py": "apply_policy=False",
            "agent_fix_verify.py": "apply_policy=False",
            "harness_verify.py": "apply_policy=False",
        }
        for filename, expected_arg in expected.items():
            text = (services_dir / filename).read_text()
            assert "create_selected_harness_run(" in text, filename
            assert expected_arg in text, f"{filename} missing {expected_arg}"


# ---------------------------------------------------------------------------
# 5. Realistic limit-stop ending, retry guard, resume & raise-and-continue
# ---------------------------------------------------------------------------


class TestLimitStopLifecycleAndResume:
    def test_recorded_limit_stop_ending_finalize_raise_and_continue(
        self,
        auth_client,
        user,
        workspace,
        settings,
        cloud_billing,
        monkeypatch,
        workflow,
        django_capture_on_commit_callbacks,
    ):
        from ee.usage.services import emitter

        _set_org_check_allowed(monkeypatch, allowed=True)
        monkeypatch.setattr(emitter, "emit", lambda _ev: None)
        monkeypatch.setattr(
            seal_hosted_harness_usage,
            "apply_async",
            lambda args, **_: seal_hosted_harness_usage._original_func(*args),
        )

        env = _env_with_scenarios(user, workspace, settings)
        SimulationRunPolicy.no_workspace_objects.create(
            organization=user.organization,
            workspace=workspace,
            max_run_credits=200,
            updated_by=user,
        )
        run, _ = create_selected_harness_run(
            env,
            scenario_keys=["scenario-a", "scenario-b"],
            trials=1,
            idempotency_key="limit-lifecycle",
            max_credits=50,
            apply_policy=True,
        )
        attempt1 = register_attempt(run.id, endpoint_base_url=BASE_URL).attempt
        call_a, call_b = CallExecution.no_workspace_objects.filter(
            test_execution_id=run.test_execution_id
        ).order_by("call_metadata__harness_scenario_key")

        # Call A completes & reports 25,000,000 text tokens ($50.00 = 50 credits, OME-1975).
        call_a.status = CallExecution.CallStatus.COMPLETED
        call_a.completed_at = timezone.now()
        call_a.call_metadata = {**(call_a.call_metadata or {}), "eval_completed": True}
        call_a.save(update_fields=["status", "completed_at", "call_metadata"])
        receipt_a = _result(run, call_a)
        exec_a_key = receipt_a.execution.execution_key
        harness_usage.record_harness_usage(
            attempt1,
            _usage_report([_usage_record(scenario_key=exec_a_key, amount=25_000_000)]),
        )

        # Call B asks gate -> refused 402 RUN_CREDIT_LIMIT.
        denied = harness_usage.check_harness_usage(attempt1, "text_call")
        assert denied["allowed"] is False
        assert denied["error_code"] == "RUN_CREDIT_LIMIT"

        # Guest posts usage_exhausted receipt for Call B (call=None, domain=platform_sync)
        # and terminates with terminal_stage='completed'.
        _result(
            run,
            call_b,
            status="errored",
            body={
                "call": None,
                "failure": _failure("platform_sync", "usage_exhausted"),
            },
        )
        call_b.status = CallExecution.CallStatus.CANCELLED
        call_b.completed_at = timezone.now()
        call_b.call_metadata = {**(call_b.call_metadata or {}), "eval_completed": True}
        call_b.save(update_fields=["status", "completed_at", "call_metadata"])

        # Cleanup with retry_pending=True MUST NOT enter RETRY_WAIT for usage_exhausted!
        attempt1.provider_ref = "sandbox-1"
        attempt1.terminal_stage = "completed"
        attempt1.terminal_event_received = True
        attempt1.save(
            update_fields=[
                "provider_ref",
                "terminal_stage",
                "terminal_event_received",
                "updated_at",
            ]
        )
        record_cleanup(
            attempt1.id,
            provider_ref="sandbox-1",
            verified_absent=True,
            retry_pending=True,
        )
        run.refresh_from_db()
        assert run.state == HostedHarnessJob.State.COMPLETED

        # Seal attempt1 + settle_run -> finalized!
        seal_hosted_harness_usage._original_func(str(attempt1.id))
        TestExecution.no_workspace_objects.filter(id=run.test_execution_id).update(
            status=TestExecution.ExecutionStatus.EVALUATING
        )
        with django_capture_on_commit_callbacks(execute=True):
            assert settle_run(run.test_execution_id) is True
        run.refresh_from_db()
        assert run.cost_final_at is not None
        assert run.final_usd == Decimal("50.0000")

        # Read v3 calls endpoint & harness job detail: verify header + drawer cost.
        v3_resp = auth_client.get(
            f"/simulate/v3/test-executions/{run.test_execution_id}/calls/"
        )
        assert v3_resp.status_code == 200, v3_resp.content
        v3_exec = (v3_resp.json().get("result") or v3_resp.json())["execution"]
        assert v3_exec["cost"]["credits"] == 50.0
        assert v3_exec["cost"]["state"] == "final"
        assert v3_exec["cost"]["stopped_by"] == "run_limit"
        assert v3_exec["cost"]["not_started"] == 1
        assert v3_exec["resume"]["resumable"] is True
        assert v3_exec["resume"]["unfinished"] == 1

        # Plain resume (without max_credits) -> 409 run_limit_reached
        plain_resume = auth_client.post(
            f"/simulate/test-executions/{run.test_execution_id}/rerun-calls/",
            {"rerun_type": "call_and_eval", "unfinished_only": True},
            format="json",
        )
        assert plain_resume.status_code == 409
        assert plain_resume.json()["error"] == "run_limit_reached"

        # Chosen-call rerun at limit -> 409 run_limit_reached
        chosen_rerun = auth_client.post(
            f"/simulate/test-executions/{run.test_execution_id}/rerun-calls/",
            {"rerun_type": "call_and_eval", "call_execution_ids": [str(call_a.id)]},
            format="json",
        )
        assert chosen_rerun.status_code == 409
        assert chosen_rerun.json()["error"] == "run_limit_reached"

        # max_credits without unfinished_only -> 400
        bad_shape = auth_client.post(
            f"/simulate/test-executions/{run.test_execution_id}/rerun-calls/",
            {
                "rerun_type": "call_and_eval",
                "call_execution_ids": [str(call_a.id)],
                "max_credits": 150,
            },
            format="json",
        )
        assert bad_shape.status_code == 400

        # max_credits not strictly above spent (50) -> 422 run_limit_too_low
        too_low = auth_client.post(
            f"/simulate/test-executions/{run.test_execution_id}/rerun-calls/",
            {"rerun_type": "call_and_eval", "unfinished_only": True, "max_credits": 50},
            format="json",
        )
        assert too_low.status_code == 422
        assert too_low.json()["error"] == "run_limit_too_low"
        assert too_low.json()["current_usage"] == 50.0

        # max_credits above workspace policy (200) -> 422 run_limit_over_policy
        over_policy = auth_client.post(
            f"/simulate/test-executions/{run.test_execution_id}/rerun-calls/",
            {
                "rerun_type": "call_and_eval",
                "unfinished_only": True,
                "max_credits": 500,
            },
            format="json",
        )
        assert over_policy.status_code == 422
        assert over_policy.json()["error"] == "run_limit_over_policy"
        assert over_policy.json()["max_allowed"] == 200

        # Raise & continue with max_credits=150 -> 202, queues ONLY Call B!
        raised = auth_client.post(
            f"/simulate/test-executions/{run.test_execution_id}/rerun-calls/",
            {
                "rerun_type": "call_and_eval",
                "unfinished_only": True,
                "max_credits": 150,
            },
            format="json",
        )
        assert raised.status_code == 202, raised.content
        assert raised.json()["successful_reruns"] == [str(call_b.id)]

        run.refresh_from_db()
        assert run.max_credits == 150
        assert run.limit_reached_at is None
        assert run.cost_final_at is None
        assert run.final_usd is None
        assert run.cost_adjusted_at is None
        assert "usage_limit" not in (run.payload.get("metadata") or {})

    @pytest.mark.parametrize(
        "terminal_state",
        [
            HostedHarnessJob.State.COMPLETED,
            HostedHarnessJob.State.FAILED,
            HostedHarnessJob.State.CANCELED,
        ],
    )
    def test_usage_limit_stop_resumable_in_any_terminal_state(
        self, finished_run, calls, terminal_state
    ):
        call_a, call_b = calls
        _result(finished_run, call_a)
        _result(
            finished_run,
            call_b,
            status="errored",
            body={
                "call": None,
                "failure": _failure("platform_sync", "usage_exhausted"),
            },
        )
        HostedHarnessJob.no_workspace_objects.filter(id=finished_run.id).update(
            state=terminal_state, limit_reached_at=timezone.now()
        )
        finished_run.refresh_from_db()

        res = check_resume(finished_run.test_execution)
        assert isinstance(res, Resumable)
        assert [c.call_execution_id for c in res.unfinished] == [call_b.id]

    def test_org_refusal_stop_allows_plain_resume_without_new_limit(
        self, finished_run, calls, user, workflow
    ):
        call_a, call_b = calls
        _result(finished_run, call_a)
        _result(
            finished_run,
            call_b,
            status="errored",
            body={
                "call": None,
                "failure": _failure("platform_sync", "usage_exhausted"),
            },
        )
        payload = dict(finished_run.payload)
        payload["metadata"] = {
            **(payload.get("metadata") or {}),
            "usage_limit": {
                "allowed": False,
                "error_code": "FREE_TIER_LIMIT",
                "message": "Free tier limit reached",
            },
        }
        HostedHarnessJob.no_workspace_objects.filter(id=finished_run.id).update(
            state=HostedHarnessJob.State.COMPLETED,
            limit_reached_at=None,
            payload=payload,
        )
        finished_run.refresh_from_db()

        resumed = resume_run(finished_run.test_execution, user=user)
        assert resumed == [call_b.id]

    def test_a_resume_records_that_the_hosted_harness_records_the_run(
        self, finished_run, calls, user, workflow
    ):
        # A run started before runs recorded who records their results, so the
        # resume's own write is what records it.
        call_a, call_b = calls
        _result(finished_run, call_a)
        _result(
            finished_run,
            call_b,
            status="errored",
            body={
                "call": None,
                "failure": _failure("platform_sync", "usage_exhausted"),
            },
        )
        payload = dict(finished_run.payload)
        payload["metadata"] = {
            **(payload.get("metadata") or {}),
            "usage_limit": {
                "allowed": False,
                "error_code": "FREE_TIER_LIMIT",
                "message": "Free tier limit reached",
            },
        }
        HostedHarnessJob.no_workspace_objects.filter(id=finished_run.id).update(
            state=HostedHarnessJob.State.COMPLETED,
            limit_reached_at=None,
            payload=payload,
        )
        finished_run.refresh_from_db()
        execution = finished_run.test_execution
        metadata = dict(execution.execution_metadata or {})
        metadata.pop("result_sink", None)
        TestExecution.no_workspace_objects.filter(id=execution.id).update(
            execution_metadata=metadata
        )

        resumed = resume_run(finished_run.test_execution, user=user)

        assert resumed == [call_b.id]
        execution.refresh_from_db()
        assert execution.execution_metadata["result_sink"] == "hosted_harness"

    def test_chosen_call_rerun_below_limit_succeeds_and_resets_finalization(
        self, finished_run, calls, cloud_billing, workflow
    ):
        call_a, _ = calls
        HostedHarnessJob.no_workspace_objects.filter(id=finished_run.id).update(
            max_credits=500,
            fix_cost_usd=Decimal("0.2000"),
            final_usd=Decimal("0.2000"),
            cost_final_at=timezone.now(),
        )
        finished_run.refresh_from_db()

        resumed = rerun_calls_in_run(finished_run.test_execution, [call_a.id])
        assert resumed.id == finished_run.id
        finished_run.refresh_from_db()
        assert finished_run.cost_final_at is None
        assert finished_run.final_usd is None
        assert finished_run.cost_adjusted_at is None


# ---------------------------------------------------------------------------
# 6. Finalize idempotency & late-usage detail (Q5)
# ---------------------------------------------------------------------------


class TestFinalizeIdempotencyAndLateUsage:
    def test_finalize_idempotent_in_both_orders_and_late_usage_rows(
        self, finished_run, calls, cloud_billing
    ):
        call_a, _ = calls
        receipt_a = _result(finished_run, call_a)
        exec_a_key = receipt_a.execution.execution_key
        attempt = finished_run.attempts.order_by("attempt_number").first()
        attempt.usage_report = _usage_report(
            [_usage_record(scenario_key=exec_a_key, amount=100_000)]
        )  # $0.20
        attempt.save(update_fields=["usage_report"])

        # Order 1: seal first while test_execution is EVALUATING -> fix_cost_usd set,
        # cost_final_at stays None (provisional).
        TestExecution.no_workspace_objects.filter(
            id=finished_run.test_execution_id
        ).update(status=TestExecution.ExecutionStatus.EVALUATING)
        receipt = HostedHarnessCleanupReceipt.no_workspace_objects.get(attempt=attempt)
        receipt.details = {
            **receipt.details,
            "usage_sealed_at": timezone.now().isoformat(),
        }
        receipt.save(update_fields=["details"])

        assert harness_usage.finalize_run_cost(finished_run.id) is False
        finished_run.refresh_from_db()
        assert finished_run.fix_cost_usd == Decimal("0.2000")
        assert finished_run.cost_final_at is None

        # Settle test_execution -> finalize_run_cost locks final_usd & cost_final_at!
        TestExecution.no_workspace_objects.filter(
            id=finished_run.test_execution_id
        ).update(status=TestExecution.ExecutionStatus.COMPLETED)
        accrue_run_eval_cost(finished_run.test_execution_id, 10)  # $0.10
        assert harness_usage.finalize_run_cost(finished_run.id) is True
        finished_run.refresh_from_db()
        assert finished_run.cost_final_at is not None
        assert finished_run.final_usd == Decimal("0.3000")
        assert finished_run.cost_adjusted_at is None

        # Calling finalize_run_cost again is a strict idempotent no-op.
        assert harness_usage.finalize_run_cost(finished_run.id) is False

        # Late simulation usage arrives -> updates fix_cost_usd & stamps cost_adjusted_at,
        # preserving final_usd!
        attempt.usage_report = _usage_report(
            [
                _usage_record(scenario_key=exec_a_key, amount=100_000),
                _usage_record(scenario_key=exec_a_key, amount=50_000),
            ]
        )  # $0.30 sim + $0.10 eval = $0.40 total vs $0.30 final
        attempt.save(update_fields=["usage_report"])
        assert harness_usage.finalize_run_cost(finished_run.id) is True
        finished_run.refresh_from_db()
        assert finished_run.fix_cost_usd == Decimal("0.3000")
        assert finished_run.final_usd == Decimal("0.3000")
        assert finished_run.cost_adjusted_at is not None

        detail = run_cost_detail(finished_run)
        assert detail is not None
        assert detail["state"] == "final"
        assert detail["credits"] == 0.4
        assert detail["final_credits"] == 0.3
        assert detail["late_usage_credits"] == 0.1
        assert detail["cost_adjusted_at"] is not None

    def test_finalize_order_2_settle_before_seal(
        self, finished_run, calls, cloud_billing
    ):
        call_a, _ = calls
        receipt_a = _result(finished_run, call_a)
        exec_a_key = receipt_a.execution.execution_key
        attempt = finished_run.attempts.order_by("attempt_number").first()
        attempt.usage_report = _usage_report(
            [_usage_record(scenario_key=exec_a_key, amount=50_000)]
        )  # $0.10
        attempt.save(update_fields=["usage_report"])
        # Execution is COMPLETED, but cleanup receipt has no usage_sealed_at yet.
        assert harness_usage.finalize_run_cost(finished_run.id) is False
        finished_run.refresh_from_db()
        assert finished_run.cost_final_at is None

        receipt = HostedHarnessCleanupReceipt.no_workspace_objects.get(attempt=attempt)
        receipt.details = {
            **receipt.details,
            "usage_sealed_at": timezone.now().isoformat(),
        }
        receipt.save(update_fields=["details"])
        assert harness_usage.finalize_run_cost(finished_run.id) is True
        finished_run.refresh_from_db()
        assert finished_run.final_usd == Decimal("0.1000")


# ---------------------------------------------------------------------------
# 7. Native voice per-call cap, resume, & finalization (Kartik Q2)
# ---------------------------------------------------------------------------


class TestNativeVoiceRunBudgets:
    def _native_voice_setup(self, user, workspace):
        agent = AgentDefinition.objects.create(
            organization=user.organization,
            workspace=workspace,
            agent_name="Native Voice Agent",
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            contact_number="+15550001234",
            inbound=True,
            description="Native Voice Agent",
            languages=["en"],
        )
        run_test = RunTest.objects.create(
            organization=user.organization,
            workspace=workspace,
            name="Native Voice Test",
            agent_definition=agent,
        )
        scenario_a = Scenarios.objects.create(
            organization=user.organization,
            workspace=workspace,
            name="Voice A",
            description="A",
            status="Completed",
        )
        scenario_b = Scenarios.objects.create(
            organization=user.organization,
            workspace=workspace,
            name="Voice B",
            description="B",
            status="Completed",
        )
        run_test.scenarios.add(scenario_a, scenario_b)
        return run_test, scenario_a, scenario_b

    def test_native_voice_execute_applies_policy_and_refuses_over_policy(
        self, auth_client, user, workspace, settings, cloud_billing, monkeypatch
    ):
        run_test, s_a, _ = self._native_voice_setup(user, workspace)
        SimulationRunPolicy.no_workspace_objects.create(
            organization=user.organization,
            workspace=workspace,
            max_run_credits=100,
            updated_by=user,
        )
        monkeypatch.setattr(
            "simulate.views.run_test.app_settings.HOSTED_RUNNER_VOICE_ENABLED",
            False,
            raising=False,
        )
        monkeypatch.setattr(
            "simulate.views.run_test._voice_sim_gate_response", lambda *a, **kw: None
        )
        monkeypatch.setattr(
            "simulate.temporal.client.start_test_execution_workflow",
            lambda **kwargs: "wf-native-1",
        )

        # Over policy -> 422 run_limit_over_policy
        over = auth_client.post(
            f"/simulate/run-tests/{run_test.id}/execute/",
            {"scenario_ids": [str(s_a.id)], "max_credits": 250},
            format="json",
        )
        assert over.status_code == 422, over.content
        assert over.json()["error"] == "run_limit_over_policy"

        # Omitted -> inherits policy default 100
        ok = auth_client.post(
            f"/simulate/run-tests/{run_test.id}/execute/",
            {"scenario_ids": [str(s_a.id)]},
            format="json",
        )
        assert ok.status_code == 200, ok.content
        body = ok.json().get("result") or ok.json()
        assert body["max_credits"] == 100
        execution = TestExecution.no_workspace_objects.get(id=body["execution_id"])
        assert execution.execution_metadata["run_budget"]["max_credits"] == 100

    @pytest.mark.django_db(transaction=True)
    def test_native_voice_check_call_balance_enforces_cap_and_resume(
        self, auth_client, user, workspace, cloud_billing, monkeypatch
    ):
        run_test, s_a, s_b = self._native_voice_setup(user, workspace)
        _set_org_check_allowed(monkeypatch, allowed=True)
        execution = TestExecution.no_workspace_objects.create(
            run_test=run_test,
            agent_definition=run_test.agent_definition,
            status=TestExecution.ExecutionStatus.RUNNING,
            execution_metadata={
                "run_budget": {"max_credits": 16, "eval_cost_usd": "0.0000"}
            },
        )
        # Call A used 12,000 seconds (200 voice minutes @ $0.08/min = $16.00 = 16 credits, OME-1975).
        call_a = CallExecution.no_workspace_objects.create(
            test_execution=execution,
            scenario=s_a,
            phone_number="+15550001234",
            status=CallExecution.CallStatus.COMPLETED,
            duration_seconds=12000,
            call_metadata={"eval_completed": True},
        )
        call_b = CallExecution.no_workspace_objects.create(
            test_execution=execution,
            scenario=s_b,
            phone_number="+15550001234",
            status=CallExecution.CallStatus.PENDING,
            call_metadata={},
        )

        # Call B asks check_call_balance -> refused RUN_CREDIT_LIMIT, marked usage_exhausted!
        res = asyncio.run(
            check_call_balance(
                CheckBalanceInput(
                    org_id=str(user.organization.id),
                    estimated_duration_minutes=5,
                    test_execution_id=str(execution.id),
                    call_id=str(call_b.id),
                )
            )
        )
        assert res.sufficient is False
        assert res.error_code == "RUN_CREDIT_LIMIT"

        call_b.refresh_from_db()
        assert call_b.call_metadata["failure_code"] == "usage_exhausted"
        assert call_b.call_metadata["failure_domain"] == "platform_sync"
        # CallExecutionWorkflow cancels the call on !balance_result.allowed.
        call_b.status = CallExecution.CallStatus.CANCELLED
        call_b.save(update_fields=["status"])

        execution.status = TestExecution.ExecutionStatus.COMPLETED
        execution.save(update_fields=["status"])
        assert harness_usage.finalize_native_run_cost(execution.id) is True
        execution.refresh_from_db()

        summary = run_cost_summary(execution, None)
        assert summary is not None
        assert summary["credits"] == 16.0
        assert summary["state"] == "final"
        assert summary["stopped_by"] == "run_limit"
        assert summary["not_started"] == 1

        # Late eval accrual on native run updates eval_cost_usd & stamps cost_adjusted_at ($4.00 = 4 credits).
        accrue_run_eval_cost(execution.id, 400)
        execution.refresh_from_db()
        summary_adj = run_cost_summary(execution, None)
        assert summary_adj["credits"] == 20.0
        assert summary_adj["final_credits"] == 16.0
        assert summary_adj["late_usage_credits"] == 4.0
        assert summary_adj["cost_adjusted_at"] is not None

        # Resume state shows native run is resumable (1 unfinished).
        r_state = resume_state(execution)
        assert r_state.resumable is True
        assert r_state.finished == 1
        assert r_state.unfinished == 1

        # Plain resume refused (409 run_limit_reached).
        plain = auth_client.post(
            f"/simulate/test-executions/{execution.id}/rerun-calls/",
            {"rerun_type": "call_and_eval", "unfinished_only": True},
            format="json",
        )
        assert plain.status_code == 409
        assert plain.json()["error"] == "run_limit_reached"

        # Chosen-call rerun at limit refused (409 run_limit_reached).
        chosen = auth_client.post(
            f"/simulate/test-executions/{execution.id}/rerun-calls/",
            {"rerun_type": "call_and_eval", "call_execution_ids": [str(call_a.id)]},
            format="json",
        )
        assert chosen.status_code == 409
        assert chosen.json()["error"] == "run_limit_reached"

        # Raise & continue -> 202, resumes ONLY call_b!
        with patch(
            "simulate.temporal.client.rerun_call_executions",
            return_value={"merged": False, "workflow_id": "wf-rerun-native"},
        ) as mock_rerun:
            raised = auth_client.post(
                f"/simulate/test-executions/{execution.id}/rerun-calls/",
                {
                    "rerun_type": "call_and_eval",
                    "unfinished_only": True,
                    "max_credits": 50,
                },
                format="json",
            )
        assert raised.status_code == 202, raised.content
        assert raised.json()["successful_reruns"] == [str(call_b.id)]
        mock_rerun.assert_called_once()
        execution.refresh_from_db()
        budget = execution.execution_metadata["run_budget"]
        assert budget["max_credits"] == 50
        assert budget["limit_reached_at"] is None
        assert budget["cost_final_at"] is None


# ---------------------------------------------------------------------------
# 8. Estimator (all 6 cases) & run-plan endpoint
# ---------------------------------------------------------------------------


class TestRunCostEstimator:
    def _add_finalized_run(
        self,
        env: HostedHarnessJob,
        *,
        billable_calls: int,
        sim_usd: Decimal,
        eval_usd: Decimal = Decimal(0),
        cost_final_at=None,
        grading_snapshot: dict | None = None,
        is_verify: bool = False,
    ) -> HostedHarnessJob:
        keys = list(env.scenario_registrations.values_list("scenario_key", flat=True))[
            : max(1, min(billable_calls, 10))
        ]
        run, _ = create_selected_harness_run(
            env,
            scenario_keys=keys,
            trials=max(1, (billable_calls + len(keys) - 1) // len(keys)),
            idempotency_key=f"basis-{uuid4()}",
            apply_policy=False,
        )
        attempt = register_attempt(run.id, endpoint_base_url=BASE_URL).attempt
        execs = list(HostedHarnessExecution.no_workspace_objects.filter(job=run))
        for idx in range(billable_calls):
            ex = execs[idx]
            HostedHarnessReceipt.no_workspace_objects.create(
                job=run,
                attempt=attempt,
                scenario=ex.source_scenario,
                execution=ex,
                attempt_number=1,
                digest=f"sha256:{idx:064x}",
                status="passed",
                body={
                    "status": "passed",
                    "call": {"duration_ms": 1000},
                    "failure": None,
                },
            )
        if run.test_execution_id:
            if grading_snapshot is not None:
                TestExecution.no_workspace_objects.filter(
                    id=run.test_execution_id
                ).update(execution_metadata={GRADING_SNAPSHOT_KEY: grading_snapshot})
            else:
                TestExecution.no_workspace_objects.filter(
                    id=run.test_execution_id
                ).update(execution_metadata={})
        HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
            state=HostedHarnessJob.State.COMPLETED,
            fix_cost_usd=sim_usd,
            fix_eval_cost_usd=eval_usd,
            final_usd=sim_usd + eval_usd,
            cost_final_at=cost_final_at or timezone.now(),
            verify_of=env if is_verify else None,
        )
        run.refresh_from_db()
        return run

    def test_estimate_run_all_6_cases(
        self, auth_client, user, workspace, settings, cloud_billing
    ):
        env = _env_with_scenarios(
            user, workspace, settings, keys=[f"s-{i}" for i in range(6)]
        )
        SimulationRunPolicy.no_workspace_objects.create(
            organization=user.organization,
            workspace=workspace,
            max_run_credits=300,
            updated_by=user,
        )

        # Case 1: no_history (also ignores runs with <5 billable calls or verify runs)
        assert estimate_run(env, calls=6, voice=False)["reason"] == "no_history"
        self._add_finalized_run(env, billable_calls=4, sim_usd=Decimal("0.4000"))
        self._add_finalized_run(
            env, billable_calls=5, sim_usd=Decimal("0.5000"), is_verify=True
        )
        assert estimate_run(env, calls=6, voice=False)["reason"] == "no_history"

        # Case 2: 1 basis run (legacy without grading_snapshot -> adds assumption note)
        base_time = timezone.now() - timedelta(hours=10)
        self._add_finalized_run(
            env,
            billable_calls=5,
            sim_usd=Decimal("0.5000"),  # 50 credits / 5 = 10 credits/call
            cost_final_at=base_time,
            grading_snapshot=None,
        )
        est_1 = estimate_run(env, calls=6, voice=False)
        assert est_1["available"] is True
        assert est_1["basis_runs"] == 1
        assert est_1["low"] == 0.6
        assert est_1["high"] == 0.6
        assert est_1["max_allowed"] == 300
        assert "Evaluations may have changed since." in est_1["assumptions"]

        # Case 3: eval-set mismatch is skipped
        self._add_finalized_run(
            env,
            billable_calls=5,
            sim_usd=Decimal("5.0000"),  # 100 credits/call — must be skipped!
            cost_final_at=base_time + timedelta(hours=1),
            grading_snapshot={
                "eval_hashes": {"other-eval": "abc"},
                "enable_tool_evaluation": False,
            },
        )
        est_still_1 = estimate_run(env, calls=6, voice=False)
        assert est_still_1["basis_runs"] == 1
        assert est_still_1["high"] == 0.6

        # Case 4: 5+ matching runs -> caps at 5 newest (dropping the oldest 10 cr/call run!)
        matching_snapshot = {"eval_hashes": {}, "enable_tool_evaluation": False}
        for i, sim in enumerate(
            [
                Decimal("0.1000"),  # 2 cr/call
                Decimal("0.2000"),  # 4 cr/call
                Decimal("0.3000"),  # 6 cr/call
                Decimal("0.4000"),  # 8 cr/call
                Decimal("0.2500"),  # 5 cr/call
            ],
            start=2,
        ):
            self._add_finalized_run(
                env,
                billable_calls=5,
                sim_usd=sim,
                cost_final_at=base_time + timedelta(hours=i),
                grading_snapshot=matching_snapshot,
            )
        est_5 = estimate_run(env, calls=10, voice=False)
        assert est_5["available"] is True
        assert est_5["basis_runs"] == 5
        assert est_5["per_call_low"] == 0.02
        assert est_5["per_call_high"] == 0.08
        assert est_5["low"] == 0.2
        assert est_5["high"] == 0.8
        assert "Evaluations may have changed since." not in est_5["assumptions"]

        # run-plan endpoint multiplies by trials (6 scenarios * 3 trials = 18 calls)
        plan_resp = auth_client.get(
            f"/simulate/api/harness-environments/{env.id}/run-plan/?trials=3"
        )
        assert plan_resp.status_code == 200, plan_resp.content
        plan_cost = plan_resp.json()["cost"]
        assert plan_cost["available"] is True
        assert plan_cost["low"] == 0.36
        assert plan_cost["high"] == 1.44
        assert plan_cost["max_allowed"] == 300

        # Case 5: no_price
        cloud_billing["text_sim_tokens"] = []
        est_no_price = estimate_run(env, calls=6, voice=False)
        assert est_no_price["available"] is False
        assert est_no_price["reason"] == "no_price"

    def test_estimate_run_billing_off(self, user, workspace, settings, oss_billing):
        env = _env_with_scenarios(user, workspace, settings)
        est = estimate_run(env, calls=2, voice=False)
        assert est["available"] is False
        assert est["reason"] == "billing_off"
        assert est["max_allowed"] is None


# ---------------------------------------------------------------------------
# 9. Serializers sum invariant, Run Policy RBAC, & OSS refusal
# ---------------------------------------------------------------------------


class TestCostSerializersPolicyRBACAndOSS:
    def test_cost_detail_by_action_sum_invariant_and_pricing_failure(
        self, finished_run, cloud_billing, monkeypatch
    ):
        HostedHarnessJob.no_workspace_objects.filter(id=finished_run.id).update(
            fix_cost_usd=Decimal("0.0033"),
            fix_eval_cost_usd=Decimal("0.0067"),
            final_usd=Decimal("0.0100"),
            cost_final_at=timezone.now(),
        )
        finished_run.refresh_from_db()

        detail = run_cost_detail(finished_run)
        assert detail is not None
        assert len(detail["by_action"]) == 2
        assert detail["by_action"][0]["action"] == "simulation"
        assert detail["by_action"][1]["action"] == "evaluations"
        assert (
            round(
                detail["by_action"][0]["credits"] + detail["by_action"][1]["credits"], 6
            )
            == detail["credits"]
        )
        assert detail["uncounted"] == list(UNCOUNTED_ITEMS)

        # Pricing failure during provisional read -> credits=None, reason=pricing_unavailable
        HostedHarnessJob.no_workspace_objects.filter(id=finished_run.id).update(
            cost_final_at=None
        )
        finished_run.refresh_from_db()
        monkeypatch.setattr(
            "simulate.selectors.run_cost.provisional_sim_usd",
            lambda _job: (_ for _ in ()).throw(RuntimeError("pricing down")),
        )
        failed_detail = run_cost_detail(finished_run)
        assert failed_detail is not None
        assert failed_detail["credits"] is None
        assert failed_detail["reason"] == "pricing_unavailable"

    def test_run_policy_api_permissions_and_crud(
        self, auth_client, user, workspace, cloud_billing
    ):
        member_client, _ = _make_member_client(
            user.organization,
            workspace,
            level=Level.MEMBER,
            org_role=OrganizationRoles.MEMBER,
        )
        ws_admin_client, _ = _make_member_client(
            user.organization,
            workspace,
            level=Level.WORKSPACE_ADMIN,
            org_role=OrganizationRoles.MEMBER,
        )
        try:
            # Member GET -> 200, can_edit=False
            m_get = member_client.get("/simulate/api/run-policy/")
            assert m_get.status_code == 200, m_get.content
            assert m_get.json()["max_run_credits"] is None
            assert m_get.json()["can_edit"] is False
            assert m_get.json()["billing_active"] is True

            # Member PUT -> 403
            m_put = member_client.put(
                "/simulate/api/run-policy/", {"max_run_credits": 200}, format="json"
            )
            assert m_put.status_code == 403

            # Workspace admin PUT -> 200, sets ceiling
            wa_put = ws_admin_client.put(
                "/simulate/api/run-policy/", {"max_run_credits": 400}, format="json"
            )
            assert wa_put.status_code == 200, wa_put.content
            assert wa_put.json()["max_run_credits"] == 400
            assert wa_put.json()["can_edit"] is True

            # Org owner PUT -> clears ceiling with null
            clear = auth_client.put(
                "/simulate/api/run-policy/", {"max_run_credits": None}, format="json"
            )
            assert clear.status_code == 200, clear.content
            assert clear.json()["max_run_credits"] is None

            # Invalid value -> 400
            bad = auth_client.put(
                "/simulate/api/run-policy/", {"max_run_credits": 0}, format="json"
            )
            assert bad.status_code == 400
        finally:
            member_client.stop_workspace_injection()
            ws_admin_client.stop_workspace_injection()

    def test_run_policy_api_reads_and_saves_in_dollar_credits(
        self, auth_client, user, workspace, cloud_billing
    ):
        """A row still in $0.01 credits shows the ceiling runs are held to, and a
        ceiling saved over it is stored in $1.00 credits."""
        policy = SimulationRunPolicy.no_workspace_objects.create(
            organization=user.organization,
            workspace=workspace,
            max_run_credits=1500,
            credit_unit_migrated=False,
            updated_by=user,
        )
        shown = auth_client.get("/simulate/api/run-policy/")
        assert shown.status_code == 200, shown.content
        assert Decimal(str(shown.json()["max_run_credits"])) == Decimal("15")

        saved = auth_client.put(
            "/simulate/api/run-policy/", {"max_run_credits": 20}, format="json"
        )
        assert saved.status_code == 200, saved.content
        assert Decimal(str(saved.json()["max_run_credits"])) == Decimal("20")
        policy.refresh_from_db()
        assert policy.credit_unit_migrated is True
        assert harness_usage.workspace_max_run_credits(workspace.id) == Decimal("20")

        reread = auth_client.get("/simulate/api/run-policy/")
        assert Decimal(str(reread.json()["max_run_credits"])) == Decimal("20")

    def test_limit_from_a_page_that_counts_old_credits_is_refused(
        self, auth_client, user, workspace, settings, cloud_billing, workflow
    ):
        """A browser sends Origin; the current page also names its credit unit."""
        origin = {"HTTP_ORIGIN": "https://app.example.com"}
        current = {**origin, "HTTP_X_FI_CREDIT_UNIT": "usd_1"}

        def save(limit, **headers):
            return auth_client.put(
                "/simulate/api/run-policy/",
                {"max_run_credits": limit},
                format="json",
                **headers,
            )

        old_page = save(500, **origin)
        assert old_page.status_code == 422, old_page.content
        assert old_page.json()["error"] == "run_limit_page_outdated"
        assert "Reload the page" in old_page.json()["message"]
        assert not SimulationRunPolicy.no_workspace_objects.filter(
            workspace=workspace
        ).exists()

        # The current page, an API caller, and clearing the limit still work.
        for limit, headers in ((500, current), (400, {}), (None, origin)):
            saved = save(limit, **headers)
            assert saved.status_code == 200, saved.content
            assert saved.json()["max_run_credits"] == limit

        env = _env_with_scenarios(user, workspace, settings)

        def start(key, body, **headers):
            return auth_client.post(
                f"/simulate/api/harness-environments/{env.id}/run/",
                {"scenario_ids": ["scenario-a"], **body},
                format="json",
                HTTP_IDEMPOTENCY_KEY=key,
                **headers,
            )

        refused = start("old-page", {"max_credits": 500}, **origin)
        assert refused.status_code == 422, refused.content
        assert refused.json()["error"] == "run_limit_page_outdated"
        started = start("current-page", {"max_credits": 5}, **current)
        assert started.status_code == 202, started.content
        assert started.json()["max_credits"] == 5
        unlimited = start("old-page-no-limit", {}, **origin)
        assert unlimited.status_code == 202, unlimited.content

    def test_raising_a_limit_from_an_old_page_is_refused(
        self, auth_client, finished_run, cloud_billing, monkeypatch
    ):
        _set_org_check_allowed(monkeypatch, allowed=True)
        refused = auth_client.post(
            f"/simulate/test-executions/{finished_run.test_execution_id}/rerun-calls/",
            {
                "rerun_type": "call_and_eval",
                "unfinished_only": True,
                "max_credits": 500,
            },
            format="json",
            HTTP_ORIGIN="https://app.example.com",
        )
        assert refused.status_code == 422, refused.content
        assert refused.json()["error"] == "run_limit_page_outdated"

    def test_browsers_may_send_the_credit_unit_header(self):
        from simulate.services.run_limit_unit import CREDIT_UNIT_HEADER
        from tfc.settings.settings import CORS_ALLOW_HEADERS

        assert CREDIT_UNIT_HEADER.lower() in CORS_ALLOW_HEADERS

    def test_oss_refuses_limits_and_reports_billing_off(
        self,
        auth_client,
        user,
        workspace,
        settings,
        finished_run,
        oss_billing,
        workflow,
    ):
        env = _env_with_scenarios(user, workspace, settings)

        # Policy GET reports billing_active=False; PUT refuses 422 run_limit_unavailable
        pol_get = auth_client.get("/simulate/api/run-policy/")
        assert pol_get.status_code == 200
        assert pol_get.json()["billing_active"] is False
        assert pol_get.json()["limited_runs"] == []

        pol_put = auth_client.put(
            "/simulate/api/run-policy/", {"max_run_credits": 100}, format="json"
        )
        assert pol_put.status_code == 422
        assert pol_put.json()["error"] == "run_limit_unavailable"

        # Run create with max_credits -> 422 run_limit_unavailable; omitted still starts
        refused = auth_client.post(
            f"/simulate/api/harness-environments/{env.id}/run/",
            {"scenario_ids": ["scenario-a"], "max_credits": 100},
            format="json",
            HTTP_IDEMPOTENCY_KEY="oss-refused",
        )
        assert refused.status_code == 422, refused.content
        assert refused.json()["error"] == "run_limit_unavailable"

        allowed = auth_client.post(
            f"/simulate/api/harness-environments/{env.id}/run/",
            {"scenario_ids": ["scenario-a"]},
            format="json",
            HTTP_IDEMPOTENCY_KEY="oss-allowed",
        )
        assert allowed.status_code == 202

        # Cost read reports credits=None, reason=billing_off
        detail = run_cost_detail(finished_run)
        assert detail is not None
        assert detail["credits"] is None
        assert detail["reason"] == "billing_off"


# ---------------------------------------------------------------------------
# 10. Audit Regression Suite (B1-B10 + P2 cleanups)
# ---------------------------------------------------------------------------


class TestAuditRegressionsB1ToB10:
    def _native_setup(self, user, workspace, *, agent_type=None):
        from simulate.models import AgentVersion

        chosen_type = agent_type or AgentDefinition.AgentTypeChoices.VOICE
        agent = AgentDefinition.objects.create(
            organization=user.organization,
            workspace=workspace,
            agent_name=f"Agent {uuid4().hex[:6]}",
            agent_type=chosen_type,
            contact_number="+15550001234",
            inbound=True,
            description="Test agent",
            languages=["en"],
        )
        version = AgentVersion.objects.create(
            agent_definition=agent,
            organization=user.organization,
            workspace=workspace,
            version_number=1,
            status=AgentVersion.StatusChoices.ACTIVE,
            description="v1",
            configuration_snapshot={
                "agent_type": chosen_type,
                "contact_number": "+15550001234",
                "inbound": True,
            },
        )
        run_test = RunTest.objects.create(
            organization=user.organization,
            workspace=workspace,
            name=f"RunTest {uuid4().hex[:6]}",
            agent_definition=agent,
            agent_version=version,
            enable_tool_evaluation=True,
        )
        scenario_a = Scenarios.objects.create(
            organization=user.organization,
            workspace=workspace,
            name="Scenario A",
            description="A",
            status="Completed",
        )
        scenario_b = Scenarios.objects.create(
            organization=user.organization,
            workspace=workspace,
            name="Scenario B",
            description="B",
            status="Completed",
        )
        run_test.scenarios.add(scenario_a, scenario_b)
        return run_test, scenario_a, scenario_b

    def test_b1_seal_path_stamps_cost_adjusted_at_on_late_sim_usage(
        self, finished_run, cloud_billing, monkeypatch
    ):
        """Late simulation usage arriving through seal_hosted_harness_usage must stamp
        cost_adjusted_at while preserving the originally locked final_usd."""
        monkeypatch.setattr(harness_usage, "emit_harness_usage", lambda *a, **kw: None)
        attempt = finished_run.attempts.first()
        assert attempt is not None
        exec_a, exec_b = HostedHarnessExecution.no_workspace_objects.filter(
            job=finished_run
        ).order_by("execution_key")
        HostedHarnessReceipt.no_workspace_objects.update_or_create(
            job=finished_run,
            execution=exec_a,
            defaults={
                "attempt": attempt,
                "attempt_number": attempt.attempt_number,
                "scenario": exec_a.source_scenario,
                "digest": f"sha256:{1:064x}",
                "status": "passed",
                "body": {"call": {"id": "call-1"}},
            },
        )
        # Initial seal: 100,000 text tokens @ $0.000002 = $0.20 = 20 credits.
        attempt.usage_report = _usage_report(
            [_usage_record(scenario_key=exec_a.execution_key, amount=100_000)]
        )
        attempt.save(update_fields=["usage_report"])

        seal_hosted_harness_usage._original_func(str(attempt.id))
        finished_run.refresh_from_db()
        assert finished_run.cost_final_at is not None
        assert finished_run.final_usd == Decimal("0.2000")
        assert finished_run.fix_cost_usd == Decimal("0.2000")
        assert finished_run.cost_adjusted_at is None

        # Late simulation usage arrives for exec_b (+50,000 tokens = +$0.10 = +10 credits).
        HostedHarnessReceipt.no_workspace_objects.update_or_create(
            job=finished_run,
            execution=exec_b,
            defaults={
                "attempt": attempt,
                "attempt_number": attempt.attempt_number,
                "scenario": exec_b.source_scenario,
                "digest": f"sha256:{2:064x}",
                "status": "passed",
                "body": {"call": {"id": "call-2"}},
            },
        )
        attempt.usage_report = _usage_report(
            [
                _usage_record(scenario_key=exec_a.execution_key, amount=100_000),
                _usage_record(scenario_key=exec_b.execution_key, amount=50_000),
            ]
        )
        attempt.save(update_fields=["usage_report"])

        seal_hosted_harness_usage._original_func(str(attempt.id))
        finished_run.refresh_from_db()
        assert finished_run.final_usd == Decimal("0.2000")
        assert finished_run.fix_cost_usd == Decimal("0.3000")
        assert finished_run.cost_adjusted_at is not None

        detail = run_cost_detail(finished_run)
        assert detail is not None
        assert detail["credits"] == 0.3
        assert detail["final_credits"] == 0.2
        assert detail["late_usage_credits"] == 0.1

    @pytest.mark.django_db(transaction=True)
    def test_b2_finalize_computes_spend_under_lock(
        self, finished_run, user, workspace, cloud_billing, monkeypatch
    ):
        """Both finalize_run_cost and finalize_native_run_cost compute usage inside the
        select_for_update transaction rather than before acquiring the row lock."""
        from django.db import connection

        attempt = finished_run.attempts.first()
        assert attempt is not None
        receipt = HostedHarnessCleanupReceipt.no_workspace_objects.get(attempt=attempt)
        receipt.details = {
            **receipt.details,
            "usage_sealed_at": timezone.now().isoformat(),
        }
        receipt.save(update_fields=["details"])

        hosted_in_atomic: list[bool] = []
        orig_compute = harness_usage._compute_run_sim_usd

        def _spy_compute(job):
            hosted_in_atomic.append(connection.in_atomic_block)
            return orig_compute(job)

        monkeypatch.setattr(harness_usage, "_compute_run_sim_usd", _spy_compute)
        assert harness_usage.finalize_run_cost(finished_run.id) is True
        assert hosted_in_atomic == [True]

        run_test, s_a, _ = self._native_setup(user, workspace)
        execution = TestExecution.no_workspace_objects.create(
            run_test=run_test,
            agent_definition=run_test.agent_definition,
            status=TestExecution.ExecutionStatus.COMPLETED,
            execution_metadata={
                "run_budget": {"max_credits": 50, "eval_cost_usd": "0.0000"}
            },
        )
        CallExecution.no_workspace_objects.create(
            test_execution=execution,
            scenario=s_a,
            phone_number="+15550001234",
            status=CallExecution.CallStatus.COMPLETED,
            duration_seconds=60,
        )
        native_in_atomic: list[bool] = []
        orig_native = harness_usage.native_sim_usd

        def _spy_native(exec_id, **kwargs):
            native_in_atomic.append(connection.in_atomic_block)
            return orig_native(exec_id, **kwargs)

        monkeypatch.setattr(harness_usage, "native_sim_usd", _spy_native)
        assert harness_usage.finalize_native_run_cost(execution.id) is True
        assert native_in_atomic == [True]

    def test_b3_db_error_and_malformed_usage_report_fail_closed_without_500(
        self, finished_run, user, workspace, cloud_billing, monkeypatch
    ):
        """Malformed JSONB usage reports never crash SQL, and a DatabaseError inside
        pricing rolls back only an inner savepoint so the fail-closed 402 still commits."""
        from django.db import connection

        attempt = finished_run.attempts.first()
        assert attempt is not None
        attempt.usage_report = {"records": "not-a-list"}
        attempt.save(update_fields=["usage_report"])
        assert harness_usage.provisional_sim_usage(finished_run) == {
            "text_sim_tokens": Decimal(0),
            "voice_sim_minutes": Decimal(0),
        }

        attempt.usage_report = {
            "records": [
                None,
                {"id": "bad", "action": "text_call", "amount": "NaN"},
                {"id": "neg", "action": "text_call", "amount": -100},
                {"id": "ok", "action": "text_call", "amount": 5000},
            ]
        }
        attempt.save(update_fields=["usage_report"])
        assert harness_usage.provisional_sim_usage(finished_run)["text_sim_tokens"] == (
            Decimal("5000")
        )

        # Trigger a real Postgres DatabaseError inside provisional_sim_usd:
        HostedHarnessJob.no_workspace_objects.filter(id=finished_run.id).update(
            max_credits=50
        )
        _set_org_check_allowed(monkeypatch, allowed=True)

        def _broken_sql(*_a, **_kw):
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1 / 0")
            return Decimal(0), {}

        monkeypatch.setattr(harness_usage, "provisional_sim_usd", _broken_sql)
        decision = harness_usage.check_harness_usage(attempt, "text_call")
        assert decision["allowed"] is False
        assert decision["error_code"] == "usage_check_failed"
        finished_run.refresh_from_db()
        assert (
            finished_run.payload["metadata"]["usage_limit"]["error_code"]
            == "usage_check_failed"
        )

        # Same savepoint guarantee for native check_native_run_usage:
        run_test, s_a, _ = self._native_setup(user, workspace)
        execution = TestExecution.no_workspace_objects.create(
            run_test=run_test,
            agent_definition=run_test.agent_definition,
            status=TestExecution.ExecutionStatus.RUNNING,
            execution_metadata={
                "run_budget": {"max_credits": 50, "eval_cost_usd": "0.0000"}
            },
        )
        call_a = CallExecution.no_workspace_objects.create(
            test_execution=execution,
            scenario=s_a,
            phone_number="+15550001234",
            status=CallExecution.CallStatus.PENDING,
            call_metadata={},
        )
        monkeypatch.setattr(harness_usage, "native_sim_usd", _broken_sql)
        native_dec = harness_usage.check_native_run_usage(
            execution.id, call_id=call_a.id
        )
        assert native_dec["allowed"] is False
        assert native_dec["error_code"] == "usage_check_failed"
        execution.refresh_from_db()
        assert (
            execution.execution_metadata["run_budget"]["usage_limit"]["error_code"]
            == "usage_check_failed"
        )
        call_a.refresh_from_db()
        assert call_a.call_metadata["failure_code"] == "usage_exhausted"

    @pytest.mark.django_db(transaction=True)
    def test_b4_usage_check_failed_not_org_limit_and_native_org_stop_marks_exhausted(
        self, finished_run, user, workspace, cloud_billing, monkeypatch
    ):
        """usage_check_failed must not be labeled org_limit yet stays resumable; native
        org refusals record usage_limit + usage_exhausted for stopped_by and Resume."""
        from simulate.selectors.run_resume import (
            job_has_usage_refusal,
            job_stopped_by_usage_limit,
            native_has_usage_refusal,
            native_stopped_by_usage_limit,
        )

        # Hosted job halted by usage_check_failed:
        payload = dict(finished_run.payload)
        payload["metadata"] = {
            **(payload.get("metadata") or {}),
            "usage_limit": {
                "allowed": False,
                "error_code": "usage_check_failed",
                "reason": "Unable to verify run credit limit right now.",
            },
        }
        finished_run.payload = payload
        finished_run.limit_reached_at = None
        finished_run.save(update_fields=["payload", "limit_reached_at"])
        assert job_stopped_by_usage_limit(finished_run) is None
        assert job_has_usage_refusal(finished_run) is True
        # Leave one call uncharged so check_resume confirms it is still resumable.
        HostedHarnessReceipt.no_workspace_objects.filter(job=finished_run).delete()
        assert isinstance(
            check_resume(finished_run.test_execution, finished_run), Resumable
        )

        # Native run: org refusal via check_call_balance records org_limit + usage_exhausted.
        run_test, s_a, s_b = self._native_setup(user, workspace)
        execution = TestExecution.no_workspace_objects.create(
            run_test=run_test,
            agent_definition=run_test.agent_definition,
            status=TestExecution.ExecutionStatus.RUNNING,
            execution_metadata={
                "run_budget": {"max_credits": 50, "eval_cost_usd": "0.0000"}
            },
        )
        CallExecution.no_workspace_objects.create(
            test_execution=execution,
            scenario=s_a,
            phone_number="+15550001234",
            status=CallExecution.CallStatus.COMPLETED,
            duration_seconds=60,
        )
        call_b = CallExecution.no_workspace_objects.create(
            test_execution=execution,
            scenario=s_b,
            phone_number="+15550001234",
            status=CallExecution.CallStatus.PENDING,
            call_metadata={},
        )
        _set_org_check_allowed(
            monkeypatch,
            allowed=False,
            error_code="FREE_TIER_LIMIT",
        )
        res = asyncio.run(
            check_call_balance(
                CheckBalanceInput(
                    org_id=str(user.organization.id),
                    estimated_duration_minutes=5,
                    test_execution_id=str(execution.id),
                    call_id=str(call_b.id),
                )
            )
        )
        assert res.sufficient is False
        execution.refresh_from_db()
        call_b.refresh_from_db()
        assert call_b.call_metadata["failure_code"] == "usage_exhausted"
        assert native_stopped_by_usage_limit(execution) == "org_limit"
        assert native_has_usage_refusal(execution) is True

        execution.status = TestExecution.ExecutionStatus.COMPLETED
        execution.save(update_fields=["status"])
        assert resume_state(execution).resumable is True

        # Native usage_check_failed -> stopped_by is None, yet still resumable.
        meta = dict(execution.execution_metadata)
        meta["run_budget"]["usage_limit"] = {
            "allowed": False,
            "error_code": "usage_check_failed",
            "reason": "Unable to verify run credit limit right now.",
        }
        execution.execution_metadata = meta
        execution.save(update_fields=["execution_metadata"])
        assert native_stopped_by_usage_limit(execution) is None
        assert native_has_usage_refusal(execution) is True
        assert resume_state(execution).resumable is True

    @pytest.mark.django_db(transaction=True)
    def test_b5_settle_schedules_finalize_on_commit_and_failure_does_not_rollback(
        self,
        user,
        workspace,
        cloud_billing,
        monkeypatch,
    ):
        """_check_and_update_test_execution_completion must defer finalization to
        transaction.on_commit so a finalize error cannot roll back COMPLETED status."""
        from django.db import DatabaseError, transaction

        from simulate.services.test_executor import TestExecutor

        run_test, s_a, _ = self._native_setup(user, workspace)
        execution = TestExecution.no_workspace_objects.create(
            run_test=run_test,
            agent_definition=run_test.agent_definition,
            status=TestExecution.ExecutionStatus.EVALUATING,
            execution_metadata={
                "run_budget": {"max_credits": 50, "eval_cost_usd": "0.0000"}
            },
        )
        CallExecution.no_workspace_objects.create(
            test_execution=execution,
            scenario=s_a,
            phone_number="+15550001234",
            status=CallExecution.CallStatus.COMPLETED,
            duration_seconds=60,
            call_metadata={"eval_completed": True},
        )
        calls_seen: list[str] = []

        def _failing_finalize(exec_id):
            calls_seen.append(str(exec_id))
            raise DatabaseError("simulated finalize failure")

        monkeypatch.setattr(
            harness_usage, "finalize_run_cost_for_execution", _failing_finalize
        )
        executor = TestExecutor(initialize_voice_service=False)
        monkeypatch.setattr(executor, "_after_run_completed", lambda *_a, **_kw: None)

        with transaction.atomic():
            assert (
                executor._check_and_update_test_execution_completion(execution.id)
                is True
            )
            # Must NOT have run inline inside the atomic block!
            assert calls_seen == []

        # Runs after real commit; raised DatabaseError must NOT roll back COMPLETED.
        assert calls_seen == [str(execution.id)]
        execution.refresh_from_db()
        assert execution.status == TestExecution.ExecutionStatus.COMPLETED

    @pytest.mark.django_db(transaction=True)
    def test_b6_native_resume_dispatch_failure_returns_503_and_allows_retry(
        self, auth_client, user, workspace, cloud_billing
    ):
        """If Temporal dispatch fails during native voice resume, the run must roll back
        to a settled FAILED state with usage_exhausted intact and return retryable 503."""
        from simulate.models.run_test import CreateCallExecution

        run_test, s_a, s_b = self._native_setup(user, workspace)
        execution = TestExecution.no_workspace_objects.create(
            run_test=run_test,
            agent_definition=run_test.agent_definition,
            status=TestExecution.ExecutionStatus.COMPLETED,
            execution_metadata={
                "run_budget": {
                    "max_credits": 16,
                    "eval_cost_usd": "0.0000",
                    "limit_reached_at": timezone.now().isoformat(),
                    "usage_limit": {
                        "allowed": False,
                        "error_code": "RUN_CREDIT_LIMIT",
                        "reason": "Reached limit",
                    },
                }
            },
        )
        CallExecution.no_workspace_objects.create(
            test_execution=execution,
            scenario=s_a,
            phone_number="+15550001234",
            status=CallExecution.CallStatus.COMPLETED,
            duration_seconds=120,
            call_metadata={"eval_completed": True},
        )
        call_b = CallExecution.no_workspace_objects.create(
            test_execution=execution,
            scenario=s_b,
            phone_number="+15550001234",
            status=CallExecution.CallStatus.CANCELLED,
            call_metadata={
                "failure_code": "usage_exhausted",
                "failure_domain": "platform_sync",
            },
        )

        with patch(
            "simulate.temporal.client.rerun_call_executions",
            side_effect=RuntimeError("temporal unavailable"),
        ):
            failed = auth_client.post(
                f"/simulate/test-executions/{execution.id}/rerun-calls/",
                {
                    "rerun_type": "call_and_eval",
                    "unfinished_only": True,
                    "max_credits": 50,
                },
                format="json",
            )
        assert failed.status_code == 503, failed.content
        assert failed.json()["error"] == "scheduler_unavailable"
        assert failed.json()["retryable"] is True

        execution.refresh_from_db()
        call_b.refresh_from_db()
        assert execution.status == TestExecution.ExecutionStatus.FAILED
        assert call_b.call_metadata["failure_code"] == "usage_exhausted"
        assert not CreateCallExecution.objects.filter(call_execution=call_b).exists()
        assert resume_state(execution).resumable is True

        # Immediate retry succeeds cleanly (not 409 rerun_in_progress).
        with patch(
            "simulate.temporal.client.rerun_call_executions",
            return_value={"merged": False, "workflow_id": "wf-native-retry"},
        ):
            retried = auth_client.post(
                f"/simulate/test-executions/{execution.id}/rerun-calls/",
                {
                    "rerun_type": "call_and_eval",
                    "unfinished_only": True,
                    "max_credits": 50,
                },
                format="json",
            )
        assert retried.status_code == 202, retried.content
        assert retried.json()["successful_reruns"] == [str(call_b.id)]

    def test_b7_legacy_executor_preserves_usage_exhausted_and_chosen_rerun_fails_closed(
        self, auth_client, user, workspace, cloud_billing, monkeypatch
    ):
        """Legacy TestExecutor._execute_call must not wipe failure_code=usage_exhausted
        on save, and native chosen-call rerun must fail closed on pricing errors."""
        from simulate.services.test_executor import TestExecutor

        run_test, s_a, s_b = self._native_setup(user, workspace)
        execution = TestExecution.no_workspace_objects.create(
            run_test=run_test,
            agent_definition=run_test.agent_definition,
            status=TestExecution.ExecutionStatus.COMPLETED,
            execution_metadata={
                "run_budget": {"max_credits": 16, "eval_cost_usd": "0.0000"}
            },
        )
        call_a = CallExecution.no_workspace_objects.create(
            test_execution=execution,
            scenario=s_a,
            phone_number="+15550001234",
            status=CallExecution.CallStatus.COMPLETED,
            duration_seconds=12000,
            call_metadata={"eval_completed": True},
        )

        # 7a: Legacy _execute_call hits run limit -> call_metadata keeps usage_exhausted.
        monkeypatch.setattr(
            "simulate.services.test_executor.generate_simulator_agent_prompt",
            lambda **kw: "fallback prompt",
        )
        executor = TestExecutor(initialize_voice_service=False)
        monkeypatch.setattr(
            executor, "_validate_call_prerequisites", lambda *a, **kw: (True, None)
        )
        monkeypatch.setattr(
            executor,
            "_check_call_balance",
            lambda *a, **kw: (True, Decimal(0), Decimal(0), None),
        )
        result = executor._execute_call(
            run_test=run_test,
            scenario=s_b,
            call_data={"metadata": {}},
            test_execution_record=execution,
            user_id=str(user.id),
        )
        assert result["status"] == "failed"
        created_call = CallExecution.no_workspace_objects.get(
            id=result["call_execution_id"]
        )
        assert created_call.call_metadata["failure_code"] == "usage_exhausted"
        assert created_call.call_metadata["failure_domain"] == "platform_sync"

        # 7b: Native chosen-call rerun fails CLOSED (422 usage_check_failed) on pricing error.
        monkeypatch.setattr(
            "simulate.services.native_run_budget.native_sim_usd",
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("pricing down")),
        )
        # Clear limit_reached_at so pricing lookup is reached.
        execution.refresh_from_db()
        meta = dict(execution.execution_metadata)
        meta["run_budget"]["limit_reached_at"] = None
        execution.execution_metadata = meta
        execution.save(update_fields=["execution_metadata"])

        resp = auth_client.post(
            f"/simulate/test-executions/{execution.id}/rerun-calls/",
            {"rerun_type": "call_and_eval", "call_execution_ids": [str(call_a.id)]},
            format="json",
        )
        assert resp.status_code == 422, resp.content
        assert resp.json()["error"] == "usage_check_failed"

    def test_b8_hosted_runner_and_non_voice_refuse_explicit_max_credits_and_omit_budget(
        self, auth_client, user, workspace, cloud_billing, monkeypatch
    ):
        """Paths without per-call credit enforcement (hosted runner and non-voice native)
        refuse explicit max_credits with 422 and omit run_budget when max_credits is unset."""
        SimulationRunPolicy.no_workspace_objects.create(
            organization=user.organization,
            workspace=workspace,
            max_run_credits=100,
            updated_by=user,
        )
        text_rt, s_a, _ = self._native_setup(
            user, workspace, agent_type=AgentDefinition.AgentTypeChoices.TEXT
        )

        # Case 1: Hosted runner enabled (TEXT eligible).
        monkeypatch.setattr(
            "simulate.views.run_test.app_settings.HOSTED_RUNNER_ENABLED",
            True,
            raising=False,
        )
        monkeypatch.setattr(
            "simulate.temporal.client.start_simulation_runner_workflow",
            lambda **kwargs: "wf-hosted-runner",
        )
        refused_hr = auth_client.post(
            f"/simulate/run-tests/{text_rt.id}/execute/",
            {"scenario_ids": [str(s_a.id)], "max_credits": 50},
            format="json",
        )
        assert refused_hr.status_code == 422, refused_hr.content
        assert refused_hr.json()["error"] == "run_limit_unavailable"
        assert "Text simulations cannot have a credit limit" in str(refused_hr.json())

        ok_hr = auth_client.post(
            f"/simulate/run-tests/{text_rt.id}/execute/",
            {"scenario_ids": [str(s_a.id)]},
            format="json",
        )
        assert ok_hr.status_code == 200, ok_hr.content
        body_hr = ok_hr.json().get("result") or ok_hr.json()
        assert body_hr["max_credits"] is None
        exec_hr = TestExecution.no_workspace_objects.get(id=body_hr["execution_id"])
        assert harness_usage.NATIVE_RUN_BUDGET_KEY not in (
            exec_hr.execution_metadata or {}
        )

        # Case 2: Non-voice native (HOSTED_RUNNER_ENABLED=False, TEXT agent).
        monkeypatch.setattr(
            "simulate.views.run_test.app_settings.HOSTED_RUNNER_ENABLED",
            False,
            raising=False,
        )
        monkeypatch.setattr(
            "simulate.temporal.client.start_test_execution_workflow",
            lambda **kwargs: "wf-native-text",
        )
        refused_txt = auth_client.post(
            f"/simulate/run-tests/{text_rt.id}/execute/",
            {"scenario_ids": [str(s_a.id)], "max_credits": 50},
            format="json",
        )
        assert refused_txt.status_code == 422, refused_txt.content
        assert refused_txt.json()["error"] == "run_limit_unavailable"
        assert "Text simulations cannot have a credit limit" in str(refused_txt.json())

        ok_txt = auth_client.post(
            f"/simulate/run-tests/{text_rt.id}/execute/",
            {"scenario_ids": [str(s_a.id)]},
            format="json",
        )
        assert ok_txt.status_code == 200, ok_txt.content
        body_txt = ok_txt.json().get("result") or ok_txt.json()
        assert body_txt["max_credits"] is None
        exec_txt = TestExecution.no_workspace_objects.get(id=body_txt["execution_id"])
        assert harness_usage.NATIVE_RUN_BUDGET_KEY not in (
            exec_txt.execution_metadata or {}
        )

    @pytest.mark.parametrize(
        ("hosted_runner", "hosted_voice"),
        [(False, False), (True, False), (False, True), (True, True)],
    )
    def test_b8_policy_names_the_kinds_of_runs_that_take_the_limit(
        self,
        auth_client,
        user,
        workspace,
        cloud_billing,
        monkeypatch,
        hosted_runner,
        hosted_voice,
    ):
        """What the settings page says of the limit is what a start does."""
        for flag, value in (
            ("HOSTED_RUNNER_ENABLED", hosted_runner),
            ("HOSTED_RUNNER_VOICE_ENABLED", hosted_voice),
        ):
            monkeypatch.setattr(
                f"simulate.views.run_test.app_settings.{flag}", value, raising=False
            )
        monkeypatch.setattr(
            "simulate.services.hosted_runner.hosted_runner_supports",
            lambda *args, **kwargs: True,
        )
        for start in (
            "start_simulation_runner_workflow",
            "start_test_execution_workflow",
        ):
            monkeypatch.setattr(
                f"simulate.temporal.client.{start}", lambda **kwargs: "wf-started"
            )

        saved = auth_client.put(
            "/simulate/api/run-policy/", {"max_run_credits": 100}, format="json"
        )
        assert saved.status_code == 200, saved.content
        limited_runs = auth_client.get("/simulate/api/run-policy/").json()[
            "limited_runs"
        ]
        assert saved.json()["limited_runs"] == limited_runs
        assert "environment" in limited_runs

        kinds = AgentDefinition.AgentTypeChoices
        for kind, agent_type in (("voice", kinds.VOICE), ("text", kinds.TEXT)):
            run_test, scenario, _ = self._native_setup(
                user, workspace, agent_type=agent_type
            )
            started = auth_client.post(
                f"/simulate/run-tests/{run_test.id}/execute/",
                {"scenario_ids": [str(scenario.id)]},
                format="json",
            )
            assert started.status_code == 200, started.content
            body = started.json().get("result") or started.json()
            assert (body["max_credits"] is not None) is (kind in limited_runs), kind

    def test_b9_tool_eval_uses_cumulative_delta_and_no_ee_billing_import_in_executor(
        self, user, workspace, cloud_billing, monkeypatch
    ):
        """Tool-call evaluation accrues only per-call LLM cost deltas (not cumulative O(N^2))
        and routes pricing through harness_usage.ai_credits_for_usd with no BillingConfig import
        in test_executor.py."""
        from pathlib import Path

        from ee.usage.services.config import BillingConfig
        from simulate.services import test_executor as te_module
        from tfc.constants.api_calls import APICallStatusChoices

        assert "BillingConfig" not in Path(te_module.__file__).read_text()

        text_rt, s_a, _ = self._native_setup(
            user, workspace, agent_type=AgentDefinition.AgentTypeChoices.TEXT
        )
        execution = TestExecution.no_workspace_objects.create(
            run_test=text_rt,
            agent_definition=text_rt.agent_definition,
            agent_version=text_rt.agent_version,
            status=TestExecution.ExecutionStatus.EVALUATING,
            execution_metadata={
                "run_budget": {"max_credits": 200, "eval_cost_usd": "0.0000"}
            },
        )
        call = CallExecution.no_workspace_objects.create(
            test_execution=execution,
            scenario=s_a,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            status=CallExecution.CallStatus.COMPLETED,
            call_metadata={},
        )

        # Fake ToolEvalAgent whose cumulative llm.cost["total_cost"] goes 0 -> 0.10 -> 0.25.
        class _FakeToolAgent:
            def __init__(self):
                self.llm = SimpleNamespace(
                    model_name="gpt-4o", cost={"total_cost": 0.0}
                )
                self._steps = [0.10, 0.25]

            def _get_chat_data_from_database(self, _call):
                return {"conversation_context": "ctx"}

            def _extract_tool_calls(self, _data):
                return [
                    {"tool_name": "lookup", "tool_call_id": "tc-1"},
                    {"tool_name": "update", "tool_call_id": "tc-2"},
                ]

            def _evaluate_single_tool_call(self, **_kwargs):
                self.llm.cost["total_cost"] = self._steps.pop(0)
                return {"result": True, "summary": "ok"}

        monkeypatch.setattr(te_module, "ToolEvalAgent", _FakeToolAgent)
        monkeypatch.setattr(
            te_module,
            "log_and_deduct_cost_for_api_request",
            lambda **kw: SimpleNamespace(status=APICallStatusChoices.PROCESSING.value),
        )
        monkeypatch.setattr(
            "simulate.services.scoring_status.mark_eval_progress",
            lambda *_a, **_kw: None,
        )

        te_module.TestExecutor(initialize_voice_service=False)._run_tool_evaluation(
            call, execution
        )
        execution.refresh_from_db()

        cfg = BillingConfig.get()
        expected_credits = cfg.calculate_ai_credits(0.10) + cfg.calculate_ai_credits(
            0.15
        )
        expected_usd = (Decimal(str(expected_credits)) * Decimal("0.01")).quantize(
            Decimal("0.0001")
        )
        actual_usd = Decimal(
            execution.execution_metadata["run_budget"]["eval_cost_usd"]
        )
        assert actual_usd == expected_usd

    def test_b10_max_credits_above_int32_returns_400_across_all_endpoints(
        self, auth_client, user, workspace, settings, finished_run, cloud_billing
    ):
        """Values above Postgres 32-bit PositiveIntegerField max return 400 (never 500)."""
        from simulate.models.run_policy import MAX_RUN_CREDITS

        too_big = MAX_RUN_CREDITS + 1
        env = _env_with_scenarios(user, workspace, settings)
        voice_rt, s_a, _ = self._native_setup(user, workspace)

        r_pol = auth_client.put(
            "/simulate/api/run-policy/", {"max_run_credits": too_big}, format="json"
        )
        assert r_pol.status_code == 400, r_pol.content

        r_env = auth_client.post(
            f"/simulate/api/harness-environments/{env.id}/run/",
            {"scenario_ids": ["scenario-a"], "max_credits": too_big},
            format="json",
            HTTP_IDEMPOTENCY_KEY="b10-overflow",
        )
        assert r_env.status_code == 400, r_env.content

        r_exec = auth_client.post(
            f"/simulate/run-tests/{voice_rt.id}/execute/",
            {"scenario_ids": [str(s_a.id)], "max_credits": too_big},
            format="json",
        )
        assert r_exec.status_code == 400, r_exec.content

        r_resume = auth_client.post(
            f"/simulate/test-executions/{finished_run.test_execution_id}/rerun-calls/",
            {
                "rerun_type": "call_and_eval",
                "unfinished_only": True,
                "max_credits": too_big,
            },
            format="json",
        )
        assert r_resume.status_code == 400, r_resume.content

    def test_p2_clamp_to_policy_and_record_cleanup_org_limit_stop(
        self, finished_run, user, workspace, settings, cloud_billing
    ):
        """resolve_run_limit(clamp_to_policy=True) clamps to policy after idempotency,
        and record_cleanup avoids RETRY_WAIT on org-limit stops as well as run-limit stops."""
        SimulationRunPolicy.no_workspace_objects.create(
            organization=user.organization,
            workspace=workspace,
            max_run_credits=75,
            updated_by=user,
        )
        assert (
            harness_usage.resolve_run_limit(
                workspace.id,
                200,
                apply_policy=True,
                voice=False,
                clamp_to_policy=True,
            )
            == 75
        )
        with pytest.raises(HostedHarnessError) as exc_info:
            harness_usage.resolve_run_limit(
                workspace.id,
                200,
                apply_policy=True,
                voice=False,
                clamp_to_policy=False,
            )
        assert exc_info.value.code == "run_limit_over_policy"

        # Verify preview_run degrades cleanly if estimate_run raises unexpectedly.
        from simulate.services.harness_versioning.run_warnings import preview_run

        env = _env_with_scenarios(user, workspace, settings)
        with patch(
            "simulate.selectors.run_cost.estimate_run",
            side_effect=RuntimeError("unexpected snapshot error"),
        ):
            preview = preview_run(env)
        assert preview["cost"]["available"] is False
        assert preview["cost"]["reason"] == "no_history"

    def test_batched_run_cost_summaries_zero_n_plus_one_and_parity(
        self, user, workspace, settings, cloud_billing
    ):
        """run_cost_summaries uses 0 queries on finalized runs without refusals and
        O(1) batched queries across multiple provisional + limit-stopped runs."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from simulate.selectors.run_cost import run_cost_summaries, run_cost_summary

        env = _env_with_scenarios(user, workspace, settings)
        keys = list(env.scenario_registrations.values_list("scenario_key", flat=True))
        runs = []
        attempts = []
        for idx in range(3):
            run, _ = create_selected_harness_run(
                env,
                scenario_keys=keys,
                trials=1,
                idempotency_key=f"batch-cost-{idx}-{uuid4()}",
                max_credits=100,
                apply_policy=False,
            )
            att = register_attempt(run.id, endpoint_base_url=BASE_URL).attempt
            HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
                state=HostedHarnessJob.State.COMPLETED,
                fix_cost_usd=Decimal("0.1000"),
                final_usd=Decimal("0.1000"),
                cost_final_at=timezone.now(),
            )
            runs.append(run)
            attempts.append(att)

        executions = list(
            TestExecution.no_workspace_objects.filter(
                id__in=[r.test_execution_id for r in runs]
            ).select_related("hosted_harness_job")
        )
        # Finalized runs with no usage refusal -> 0 DB queries in batch read.
        with CaptureQueriesContext(connection) as finalized_queries:
            batched = run_cost_summaries(executions)
        assert len(finalized_queries) == 0
        for ex in executions:
            assert batched[ex.id] == run_cost_summary(ex, ex.hosted_harness_job)

        # Provisional + limit-stopped runs -> 2 batched queries total (not 2*N).
        for idx, (run, att) in enumerate(zip(runs, attempts, strict=True)):
            HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
                cost_final_at=None,
                final_usd=None,
                limit_reached_at=timezone.now(),
            )
            HostedHarnessAttempt.no_workspace_objects.filter(id=att.id).update(
                usage_report=_usage_report(
                    [_usage_record(amount=(idx + 1) * 1000, action="text_call")]
                )
            )
            ex_row = HostedHarnessExecution.no_workspace_objects.filter(job=run).first()
            assert ex_row is not None
            HostedHarnessReceipt.no_workspace_objects.create(
                job=run,
                attempt=att,
                scenario=ex_row.source_scenario,
                execution=ex_row,
                attempt_number=1,
                digest=f"sha256:batch{idx:059x}",
                status="errored",
                body={
                    "status": "errored",
                    "call": None,
                    "failure": _failure("platform_sync", "usage_exhausted"),
                },
            )
        executions = list(
            TestExecution.no_workspace_objects.filter(
                id__in=[r.test_execution_id for r in runs]
            ).select_related("hosted_harness_job")
        )
        with CaptureQueriesContext(connection) as provisional_queries:
            batched_prov = run_cost_summaries(executions)
        assert len(provisional_queries) == 2
        for ex in executions:
            assert batched_prov[ex.id] == run_cost_summary(ex, ex.hosted_harness_job)
            assert batched_prov[ex.id]["not_started"] == 1
            assert batched_prov[ex.id]["state"] == "provisional"

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        ("agent_type", "used_up", "allowed"),
        [
            (AgentDefinition.AgentTypeChoices.TEXT, "voice_call", True),
            (AgentDefinition.AgentTypeChoices.TEXT, "text_call", False),
            (AgentDefinition.AgentTypeChoices.VOICE, "voice_call", False),
            (AgentDefinition.AgentTypeChoices.VOICE, "text_call", True),
        ],
    )
    def test_up_front_and_per_call_checks_meter_the_same_call_type(
        self, user, workspace, monkeypatch, agent_type, used_up, allowed
    ):
        from ee.usage.exceptions import UsageLimitExceeded
        from ee.usage.schemas.events import CheckResult
        from ee.usage.services import metering

        checked = []

        def one_dimension_used_up(org_id, event_type, *args, **kwargs):
            checked.append(event_type)
            if event_type != used_up:
                return CheckResult(allowed=True)
            return CheckResult(
                allowed=False, error_code="FREE_TIER_LIMIT", reason="Used up"
            )

        monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
        monkeypatch.setattr(metering, "check_usage", one_dimension_used_up)
        run_test, scenario, _ = self._native_setup(
            user, workspace, agent_type=agent_type
        )
        execution = TestExecution.no_workspace_objects.create(
            run_test=run_test,
            agent_definition=run_test.agent_definition,
            status=TestExecution.ExecutionStatus.RUNNING,
        )
        call = CallExecution.no_workspace_objects.create(
            test_execution=execution,
            scenario=scenario,
            simulation_call_type=agent_type,
            status=CallExecution.CallStatus.PENDING,
            call_metadata={},
        )

        try:
            harness_usage.require_native_call_usage(run_test, execution)
            up_front = True
        except UsageLimitExceeded:
            up_front = False
        per_call = asyncio.run(
            check_call_balance(
                CheckBalanceInput(
                    org_id=str(user.organization.id),
                    estimated_duration_minutes=5,
                    test_execution_id=str(execution.id),
                    call_id=str(call.id),
                )
            )
        ).sufficient

        expected = "voice_call" if agent_type == "voice" else "text_call"
        assert checked == [expected, expected]
        assert up_front is per_call is allowed


# ---------------------------------------------------------------------------
# Run caps still stored in $0.01 credits keep their dollar meaning
# ---------------------------------------------------------------------------


class TestLegacyCentJobCaps:
    """A job row an older build wrote, or one the cap migrator has not reached,
    holds its cap in $0.01 credits (credit_unit_migrated=False)."""

    def test_gate_and_run_cost_read_an_unmigrated_cap_in_dollars(
        self, finished_run, cloud_billing, monkeypatch
    ):
        _set_org_check_allowed(monkeypatch, allowed=True)
        attempt = finished_run.attempts.order_by("attempt_number").first()
        # 5000 legacy credits = $50.00.
        HostedHarnessJob.no_workspace_objects.filter(id=finished_run.id).update(
            max_credits=5000, credit_unit_migrated=False
        )
        finished_run.refresh_from_db()
        assert run_cost_summary(finished_run.test_execution, finished_run)[
            "max_credits"
        ] == Decimal("50.00")

        # $20.00 spent -> allowed.
        attempt.usage_report = _usage_report([_usage_record(amount=10_000_000)])
        attempt.save(update_fields=["usage_report"])
        assert harness_usage.check_harness_usage(attempt, "text_call")["allowed"]

        # $50.00 spent -> refused at the $50 cap, not at $5,000.
        attempt.usage_report = _usage_report([_usage_record(amount=25_000_000)])
        attempt.save(update_fields=["usage_report"])
        denied = harness_usage.check_harness_usage(attempt, "text_call")
        assert denied["allowed"] is False
        assert denied["error_code"] == "RUN_CREDIT_LIMIT"
        assert denied["limit"] == 50

    def test_migrated_cap_is_read_as_stored(
        self, finished_run, cloud_billing, monkeypatch
    ):
        _set_org_check_allowed(monkeypatch, allowed=True)
        attempt = finished_run.attempts.order_by("attempt_number").first()
        HostedHarnessJob.no_workspace_objects.filter(id=finished_run.id).update(
            max_credits=50, credit_unit_migrated=True
        )
        attempt.usage_report = _usage_report([_usage_record(amount=25_000_000)])
        attempt.save(update_fields=["usage_report"])
        denied = harness_usage.check_harness_usage(attempt, "text_call")
        assert denied["allowed"] is False
        assert denied["limit"] == 50

    def test_chosen_call_rerun_refuses_at_an_unmigrated_cap(
        self, finished_run, calls, cloud_billing, workflow
    ):
        call_a, _ = calls
        # 50 legacy credits = $0.50, already spent.
        HostedHarnessJob.no_workspace_objects.filter(id=finished_run.id).update(
            max_credits=50,
            credit_unit_migrated=False,
            fix_cost_usd=Decimal("0.5000"),
        )
        finished_run.refresh_from_db()
        with patch(
            "simulate.services.hosted_harness._current_run_spent_credits",
            return_value=0.5,
        ):
            with pytest.raises(HostedHarnessError) as exc:
                rerun_calls_in_run(finished_run.test_execution, [call_a.id])
        assert exc.value.code == "run_limit_reached"

    def test_raised_limit_is_marked_so_the_migrator_keeps_it(
        self, finished_run, calls, user, cloud_billing, workflow
    ):
        from simulate.services.credit_cap_migration import (
            migrate_stored_simulate_credit_caps,
        )

        call_a, call_b = calls
        _result(finished_run, call_a)
        _result(
            finished_run,
            call_b,
            status="errored",
            body={
                "call": None,
                "failure": _failure("platform_sync", "usage_exhausted"),
            },
        )
        HostedHarnessJob.no_workspace_objects.filter(id=finished_run.id).update(
            state=HostedHarnessJob.State.COMPLETED,
            limit_reached_at=timezone.now(),
            max_credits=50,
            credit_unit_migrated=False,
        )
        finished_run.refresh_from_db()

        resumed = resume_run(finished_run.test_execution, user=user, max_credits=150)
        assert resumed == [call_b.id]
        finished_run.refresh_from_db()
        assert finished_run.max_credits == 150
        assert finished_run.credit_unit_migrated is True

        migrate_stored_simulate_credit_caps()
        finished_run.refresh_from_db()
        assert finished_run.max_credits == 150

    def test_run_again_inherits_an_unmigrated_cap_in_dollars(
        self, user, workspace, settings, cloud_billing, workflow
    ):
        from simulate.services.harness_provider import get_harness_provider

        env = _env_with_scenarios(user, workspace, settings)
        orig, _ = create_selected_harness_run(
            env,
            scenario_keys=["scenario-a"],
            trials=1,
            idempotency_key="legacy-cap-orig",
            max_credits=40,
            apply_policy=False,
        )
        # 4000 legacy credits = $40.00.
        HostedHarnessJob.no_workspace_objects.filter(id=orig.id).update(
            state=HostedHarnessJob.State.COMPLETED,
            current_stage="completed",
            max_credits=4000,
            credit_unit_migrated=False,
        )

        queued = get_harness_provider().rerun_saved(
            str(orig.id),
            organization=user.organization,
            workspace=workspace,
            environment_values={},
        )
        new_job = HostedHarnessJob.no_workspace_objects.get(id=queued["job"]["job_id"])
        assert new_job.max_credits == 40
        assert new_job.credit_unit_migrated is True


@pytest.mark.django_db
class TestPostRunEvalCreditLimit:
    def test_queue_eval_for_finished_calls_refuses_hosted_run_at_credit_limit(
        self, finished_run, user, workspace, cloud_billing
    ):
        from model_hub.models.evals_metric import EvalTemplate
        from simulate.models import SimulateEvalConfig
        from simulate.services.harness_run_evals import queue_eval_for_finished_calls

        job = finished_run
        execution = TestExecution.no_workspace_objects.get(id=job.test_execution_id)
        job.max_credits = 5
        job.credit_unit_migrated = True
        job.limit_reached_at = timezone.now()
        job.save(
            update_fields=[
                "max_credits",
                "credit_unit_migrated",
                "limit_reached_at",
                "updated_at",
            ]
        )

        eval_template = EvalTemplate.objects.create(
            name="post-run-budget-check",
            organization=user.organization,
            workspace=workspace,
            config={"output": "Pass/Fail"},
        )
        eval_config = SimulateEvalConfig.objects.create(
            run_test=execution.run_test,
            eval_template=eval_template,
            name="post-run-budget-check",
            config={"eval_name": "post-run-budget-check"},
            mapping={"output": "response"},
        )

        with pytest.raises(HostedHarnessError) as exc_info:
            queue_eval_for_finished_calls(execution, eval_config, keep_replaced=False)
        assert exc_info.value.status_code == 409
        assert exc_info.value.code == "run_limit_reached"

        # Also refused when limit_reached_at is unset but current spend >= max_credits
        job.limit_reached_at = None
        job.save(update_fields=["limit_reached_at", "updated_at"])
        with (
            patch(
                "simulate.services.hosted_harness._current_run_spent_credits",
                return_value=5.0,
            ),
            pytest.raises(HostedHarnessError) as exc_spend,
        ):
            queue_eval_for_finished_calls(execution, eval_config, keep_replaced=False)
        assert exc_spend.value.status_code == 409
        assert exc_spend.value.code == "run_limit_reached"

    def test_queue_eval_for_finished_calls_refuses_native_run_at_credit_limit(
        self, user, workspace, cloud_billing
    ):
        from model_hub.models.evals_metric import EvalTemplate
        from simulate.models import AgentVersion, SimulateEvalConfig
        from simulate.services.harness_run_evals import queue_eval_for_finished_calls
        from simulate.services.harness_usage import NATIVE_RUN_BUDGET_KEY

        agent = AgentDefinition.objects.create(
            organization=user.organization,
            workspace=workspace,
            agent_name="Native Budget Agent",
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            contact_number="+15550001234",
            inbound=True,
            description="Native Budget Agent",
            languages=["en"],
        )
        version = AgentVersion.objects.create(
            agent_definition=agent,
            organization=user.organization,
            workspace=workspace,
            version_number=1,
            status=AgentVersion.StatusChoices.ACTIVE,
            description="v1",
            configuration_snapshot={
                "agent_type": AgentDefinition.AgentTypeChoices.VOICE,
                "contact_number": "+15550001234",
                "inbound": True,
            },
        )
        run_test = RunTest.objects.create(
            organization=user.organization,
            workspace=workspace,
            name="Native Budget Test",
            agent_definition=agent,
            agent_version=version,
        )
        execution = TestExecution.no_workspace_objects.create(
            run_test=run_test,
            agent_definition=agent,
            agent_version=version,
            status=TestExecution.ExecutionStatus.COMPLETED,
            execution_metadata={
                NATIVE_RUN_BUDGET_KEY: {
                    "max_credits": 3,
                    "limit_reached_at": timezone.now().isoformat(),
                }
            },
        )
        eval_template = EvalTemplate.objects.create(
            name="native-post-run-check",
            organization=user.organization,
            workspace=workspace,
            config={"output": "Pass/Fail"},
        )
        eval_config = SimulateEvalConfig.objects.create(
            run_test=run_test,
            eval_template=eval_template,
            name="native-post-run-check",
            config={"eval_name": "native-post-run-check"},
            mapping={"output": "response"},
        )

        with pytest.raises(HostedHarnessError) as exc_info:
            queue_eval_for_finished_calls(execution, eval_config, keep_replaced=False)
        assert exc_info.value.status_code == 409
        assert exc_info.value.code == "run_limit_reached"
