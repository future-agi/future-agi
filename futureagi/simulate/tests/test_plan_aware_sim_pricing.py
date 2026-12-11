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
    billing_pkg.pricing_v2 = pv2_mod
    billing_pkg.billing_v2_views = views_mod
    cloud_pkg.billing = billing_pkg

    monkeypatch.setitem(sys.modules, "ee.cloud", cloud_pkg)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing", billing_pkg)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.pricing_v2", pv2_mod)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.billing_v2_views", views_mod)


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

    # Developer: 2 * $0.25 ($0.50) + 100_000 * $0.000002 * 1.2 ($0.24) = $0.7400
    dev_usd, _ = harness_usage.provisional_sim_usd(dev_job)
    assert dev_usd == Decimal("0.7400")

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
