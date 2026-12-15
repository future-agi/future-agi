"""Tests for plan-aware simulation pricing across provisional, batch, native, and limit checks."""

from __future__ import annotations

import sys
import types
import uuid
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from django.utils import timezone

from simulate.models import (
    AgentDefinition,
    CallExecution,
    HostedHarnessAttempt,
    HostedHarnessJob,
    RunTest,
    Scenarios,
    TestExecution,
)
from simulate.services import harness_usage


def _install_fake_v2_billing(
    monkeypatch,
    *,
    org_plans: dict[str, str],
    voice_plan_usd: dict[str, float],
    text_usd: float = 0.000002,
    rl_simulate_markup: float | None = None,
):
    """Install lightweight fake ee.cloud.billing modules for unit/DB verification."""
    voice_rate = SimpleNamespace(
        plan_usd=voice_plan_usd,
        usd=None,
        tiers=None,
        rl_simulate_markup=None,
    )
    text_rate = SimpleNamespace(
        plan_usd=None,
        usd=text_usd,
        tiers=None,
        rl_simulate_markup=rl_simulate_markup,
    )
    catalog = SimpleNamespace(
        usage_rates={
            "voice_sim_minutes": voice_rate,
            "simulate_text_tokens": text_rate,
        },
        rl_simulate_markup=rl_simulate_markup,
    )

    pv2_mod = types.ModuleType("ee.cloud.billing.pricing_v2")
    pv2_mod.load_catalog = lambda: catalog

    views_mod = types.ModuleType("ee.cloud.billing.billing_v2_views")
    views_mod._subscription = lambda org: SimpleNamespace(org_id=str(org.id))
    views_mod.state_for = lambda org, _sub, _cat: {
        "plan": org_plans.get(str(org.id), "developer")
    }

    cloud_pkg = sys.modules.get("ee.cloud") or types.ModuleType("ee.cloud")
    billing_pkg = sys.modules.get("ee.cloud.billing") or types.ModuleType(
        "ee.cloud.billing"
    )
    # The packages may be the real ones (an EE checkout imports them), so their
    # attributes are set through monkeypatch too: a later test in the same worker
    # then imports the real pricing, never this fake catalog.
    monkeypatch.setattr(billing_pkg, "pricing_v2", pv2_mod, raising=False)
    monkeypatch.setattr(billing_pkg, "billing_v2_views", views_mod, raising=False)
    monkeypatch.setattr(cloud_pkg, "billing", billing_pkg, raising=False)

    monkeypatch.setitem(sys.modules, "ee.cloud", cloud_pkg)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing", billing_pkg)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.pricing_v2", pv2_mod)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.billing_v2_views", views_mod)


def test_the_fake_billing_leaves_an_installed_billing_package_as_it_was(monkeypatch):
    """With the billing packages already imported, as in an EE checkout, the fake
    is gone once its test ends: the packages keep their own pricing modules."""
    real_pricing = types.ModuleType("ee.cloud.billing.pricing_v2")
    real_views = types.ModuleType("ee.cloud.billing.billing_v2_views")
    real_billing = types.ModuleType("ee.cloud.billing")
    real_billing.pricing_v2 = real_pricing
    real_billing.billing_v2_views = real_views
    real_cloud = types.ModuleType("ee.cloud")
    real_cloud.billing = real_billing
    monkeypatch.setitem(sys.modules, "ee.cloud", real_cloud)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing", real_billing)

    with pytest.MonkeyPatch.context() as inner:
        _install_fake_v2_billing(inner, org_plans={}, voice_plan_usd={})
        assert real_billing.pricing_v2 is not real_pricing

    assert real_billing.pricing_v2 is real_pricing
    assert real_billing.billing_v2_views is real_views
    assert real_cloud.billing is real_billing


@pytest.mark.django_db
def test_provisional_batch_and_native_sim_usd_use_org_plan_aware_v2_rates(
    monkeypatch, organization, workspace, user
):
    """provisional_sim_usd, provisional_sim_usd_batch, and native_sim_usd share
    dimension_unit_usd so Developer ($0.25/min), Business ($0.20/min), and
    Founder's 1.2x RL/Simulate pricing all price identically across gates."""
    from accounts.models import Organization, Workspace

    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)

    business_org = Organization.objects.create(
        name="Business Sim Org", display_name="Business Sim Org"
    )
    business_ws = Workspace.objects.create(
        name="Business WS",
        organization=business_org,
        is_default=True,
        created_by=user,
    )

    _install_fake_v2_billing(
        monkeypatch,
        org_plans={
            str(organization.id): "developer",
            str(business_org.id): "business",
        },
        voice_plan_usd={"developer": 0.25, "team": 0.25, "business": 0.20},
        text_usd=0.000002,
        rl_simulate_markup=1.2,
    )

    dev_job = HostedHarnessJob.no_workspace_objects.create(
        run_id=uuid.uuid4(),
        idempotency_key=f"dev-plan-{uuid.uuid4()}",
        request_digest="sha256:dev-plan-test",
        schema_version="1.0",
        seed=1,
        scenario_count=1,
        artifact_level="standard",
        max_artifact_bytes=1024 * 1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        organization=organization,
        workspace=workspace,
        state=HostedHarnessJob.State.RUNNING,
        payload={},
    )
    HostedHarnessAttempt.no_workspace_objects.create(
        job=dev_job,
        attempt_number=1,
        expires_at=timezone.now() + timedelta(hours=1),
        usage_report={
            "records": [
                {"action": "voice_call", "amount": 2, "outcome": "completed"},
                {"action": "text_call", "amount": 100_000, "outcome": "completed"},
            ]
        },
    )

    biz_job = HostedHarnessJob.no_workspace_objects.create(
        run_id=uuid.uuid4(),
        idempotency_key=f"biz-plan-{uuid.uuid4()}",
        request_digest="sha256:biz-plan-test",
        schema_version="1.0",
        seed=2,
        scenario_count=1,
        artifact_level="standard",
        max_artifact_bytes=1024 * 1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        organization=business_org,
        workspace=business_ws,
        state=HostedHarnessJob.State.RUNNING,
        payload={},
    )
    HostedHarnessAttempt.no_workspace_objects.create(
        job=biz_job,
        attempt_number=1,
        expires_at=timezone.now() + timedelta(hours=1),
        usage_report={
            "records": [
                {"action": "voice_call", "amount": 2, "outcome": "completed"},
            ]
        },
    )

    # Developer: 2 * $0.25 ($0.50) + 100_000 * $0.000002 ($0.20) = $0.7000.
    # Billing V2 rates model cost at list price (no FA-side markup).
    dev_usd, _ = harness_usage.provisional_sim_usd(dev_job)
    assert dev_usd == Decimal("0.7000")

    # Business: 2 * $0.20 = $0.4000
    biz_usd, _ = harness_usage.provisional_sim_usd(biz_job)
    assert biz_usd == Decimal("0.4000")

    # Batch pricing must match per-job plan-aware pricing exactly
    batched = harness_usage.provisional_sim_usd_batch([dev_job, biz_job])
    assert batched[dev_job.id][0] == dev_usd
    assert batched[biz_job.id][0] == biz_usd

    # Native voice execution uses the same org plan-aware rate ($0.20/min on Business)
    agent = AgentDefinition.no_workspace_objects.create(
        organization=business_org,
        workspace=business_ws,
        agent_name="Business Voice Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+15550001234",
        inbound=True,
        description="Business Voice Agent",
        languages=["en"],
    )
    run_test = RunTest.no_workspace_objects.create(
        organization=business_org,
        workspace=business_ws,
        name="Business Voice Test",
        agent_definition=agent,
    )
    scenario = Scenarios.no_workspace_objects.create(
        organization=business_org,
        workspace=business_ws,
        name="Voice Scenario",
        description="Voice Scenario",
        status="Completed",
    )
    native_exec = TestExecution.no_workspace_objects.create(
        run_test=run_test,
        agent_definition=agent,
        status=TestExecution.ExecutionStatus.RUNNING,
    )
    CallExecution.no_workspace_objects.create(
        test_execution=native_exec,
        scenario=scenario,
        phone_number="+15550001234",
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
        status=CallExecution.CallStatus.COMPLETED,
        duration_seconds=120,
    )
    native_usd, native_usage = harness_usage.native_sim_usd(native_exec.id)
    assert native_usage["voice_sim_minutes"] == Decimal("2")
    assert native_usd == Decimal("0.4000")


def test_v2_dimension_unit_usd_catches_catalog_error_and_falls_back(monkeypatch):
    """_v2_dimension_unit_usd catches pricing_v2.CatalogError (even when not a ValueError)
    and falls back cleanly to BillingConfig instead of raising."""
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)

    class _FakeCatalogError(Exception):
        pass

    def _broken_load_catalog():
        raise _FakeCatalogError("invalid catalog yaml")

    pv2_mod = types.ModuleType("ee.cloud.billing.pricing_v2")
    pv2_mod.CatalogError = _FakeCatalogError
    pv2_mod.load_catalog = _broken_load_catalog

    cloud_pkg = types.ModuleType("ee.cloud")
    billing_pkg = types.ModuleType("ee.cloud.billing")
    billing_pkg.pricing_v2 = pv2_mod
    cloud_pkg.billing = billing_pkg

    monkeypatch.setitem(sys.modules, "ee.cloud", cloud_pkg)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing", billing_pkg)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.pricing_v2", pv2_mod)

    fallback_config = SimpleNamespace(
        get_pricing_tiers=lambda _dim: [SimpleNamespace(price_per_unit=Decimal("0.30"))]
    )
    usage_cfg_mod = types.ModuleType("ee.usage.services.config")
    usage_cfg_mod.BillingConfig = SimpleNamespace(get=lambda: fallback_config)
    usage_pkg = types.ModuleType("ee.usage")
    usage_services_pkg = types.ModuleType("ee.usage.services")
    usage_services_pkg.config = usage_cfg_mod
    usage_pkg.services = usage_services_pkg

    monkeypatch.setitem(sys.modules, "ee.usage", usage_pkg)
    monkeypatch.setitem(sys.modules, "ee.usage.services", usage_services_pkg)
    monkeypatch.setitem(sys.modules, "ee.usage.services.config", usage_cfg_mod)

    assert harness_usage._v2_dimension_unit_usd("voice_sim_minutes") is None
    assert harness_usage.dimension_unit_usd("voice_sim_minutes") == Decimal("0.30")


@pytest.mark.django_db
def test_check_harness_usage_admission_and_inflight_cap_are_plan_aware(
    monkeypatch, organization, workspace, user
):
    """check_harness_usage enforces in-flight RUN_CREDIT_LIMIT using org plan rates:
    with a 45-credit cap and 2 voice minutes, Developer ($0.25/min = 50 credits) is
    refused while Business ($0.20/min = 40 credits) is admitted."""
    from accounts.models import Organization, Workspace

    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(harness_usage, "is_cloud_billing_active", lambda: True)
    monkeypatch.setattr(
        harness_usage,
        "check_harness_action",
        lambda _org_id, _action: {"allowed": True},
    )
    monkeypatch.setattr(
        harness_usage, "pending_eval_hold_usd", lambda _job: Decimal("0.0000")
    )

    business_org = Organization.objects.create(
        name="Business Cap Org", display_name="Business Cap Org"
    )
    business_ws = Workspace.objects.create(
        name="Business Cap WS",
        organization=business_org,
        is_default=True,
        created_by=user,
    )

    _install_fake_v2_billing(
        monkeypatch,
        org_plans={
            str(organization.id): "developer",
            str(business_org.id): "business",
        },
        voice_plan_usd={"developer": 0.25, "team": 0.25, "business": 0.20},
        text_usd=0.000002,
        rl_simulate_markup=1.2,
    )

    dev_job = HostedHarnessJob.no_workspace_objects.create(
        run_id=uuid.uuid4(),
        idempotency_key=f"dev-cap-{uuid.uuid4()}",
        request_digest="sha256:dev-cap",
        schema_version="1.0",
        seed=1,
        scenario_count=2,
        artifact_level="standard",
        max_artifact_bytes=1024 * 1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        organization=organization,
        workspace=workspace,
        state=HostedHarnessJob.State.RUNNING,
        max_credits=Decimal("0.45"),  # $1 simulation credits (V2)
        payload={},
    )
    dev_attempt = HostedHarnessAttempt.no_workspace_objects.create(
        job=dev_job,
        attempt_number=1,
        expires_at=timezone.now() + timedelta(hours=1),
        usage_report={
            "records": [{"action": "voice_call", "amount": 2, "outcome": "completed"}]
        },
    )

    biz_job = HostedHarnessJob.no_workspace_objects.create(
        run_id=uuid.uuid4(),
        idempotency_key=f"biz-cap-{uuid.uuid4()}",
        request_digest="sha256:biz-cap",
        schema_version="1.0",
        seed=2,
        scenario_count=2,
        artifact_level="standard",
        max_artifact_bytes=1024 * 1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        organization=business_org,
        workspace=business_ws,
        state=HostedHarnessJob.State.RUNNING,
        max_credits=Decimal("0.45"),  # $1 simulation credits (V2)
        payload={},
    )
    biz_attempt = HostedHarnessAttempt.no_workspace_objects.create(
        job=biz_job,
        attempt_number=1,
        expires_at=timezone.now() + timedelta(hours=1),
        usage_report={
            "records": [{"action": "voice_call", "amount": 2, "outcome": "completed"}]
        },
    )

    dev_decision = harness_usage.check_harness_usage(dev_attempt, "voice_call")
    assert dev_decision["allowed"] is False
    assert dev_decision["error_code"] == "RUN_CREDIT_LIMIT"
    assert dev_decision["current_usage"] == 0.5

    biz_decision = harness_usage.check_harness_usage(biz_attempt, "voice_call")
    assert biz_decision["allowed"] is True

    # Billing V2 keeps any RL/Simulate markup in ee's catalog, not in FA's rate.
    assert harness_usage.dimension_unit_usd(
        "text_sim_tokens", org_id=str(organization.id)
    ) == Decimal("0.000002")


@pytest.mark.django_db
def test_run_cost_and_native_run_budget_forward_org_id(
    monkeypatch, organization, workspace, user
):
    """run_cost.estimate_run and native_run_budget._native_spent_credits forward
    org_id through dimension_unit_usd / native_sim_usd so plan rates apply."""
    from simulate.selectors import run_cost
    from simulate.services import native_run_budget

    seen_org_ids: list[str | None] = []

    def _capture_unit_usd(_dimension: str, *, org_id: str | None = None, config=None):
        seen_org_ids.append(org_id)
        return Decimal("0.20")

    monkeypatch.setattr(run_cost, "is_cloud_billing_active", lambda: True)
    monkeypatch.setattr(run_cost, "workspace_max_run_credits", lambda _ws: None)
    monkeypatch.setattr(run_cost, "dimension_unit_usd", _capture_unit_usd)

    env = SimpleNamespace(
        id=uuid.uuid4(),
        workspace_id=workspace.id,
        organization_id=organization.id,
    )
    run_cost.estimate_run(env, calls=1, voice=True)
    assert seen_org_ids == [str(organization.id)]

    native_calls: list[tuple[object, str | None]] = []

    def _capture_native_sim_usd(
        execution_id, *, org_id: str | None = None, config=None
    ):
        native_calls.append((execution_id, org_id))
        return Decimal("0.4000"), {"voice_sim_minutes": Decimal("2")}

    monkeypatch.setattr(native_run_budget, "native_sim_usd", _capture_native_sim_usd)
    spent = native_run_budget._native_spent_credits(
        uuid.uuid4(), {"eval_cost_usd": "0"}, org_id=str(organization.id)
    )
    assert spent == 0.4  # $0.40 in $1 simulation credits (V2)
    assert native_calls[0][1] == str(organization.id)
