"""Tests for uniform simulation pricing across provisional, batch, native, and limit checks."""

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
    sandbox_vcpu_usd: float = 0.0014,
    sandbox_ram_usd: float = 0.0011,
    text_usd: float = 0.000002,
    model_credit_usd: float = 1.0,
):
    """Install lightweight fake ee.cloud.billing modules for Pricing V2 uniform simulation pricing.

    Separate per-minute voice_sim_minutes pricing is retired under Pricing V2;
    voice simulation follows uniform sandbox compute + model credits pricing.
    """
    vcpu_rate = SimpleNamespace(plan_usd=None, usd=sandbox_vcpu_usd, tiers=None)
    ram_rate = SimpleNamespace(plan_usd=None, usd=sandbox_ram_usd, tiers=None)
    text_rate = SimpleNamespace(plan_usd=None, usd=text_usd, tiers=None)
    model_rate = SimpleNamespace(plan_usd=None, usd=model_credit_usd, tiers=None)
    catalog = SimpleNamespace(
        usage_rates={
            "sandbox_vcpu_hours": vcpu_rate,
            "sandbox_ram_gib_hours": ram_rate,
            "simulate_text_tokens": text_rate,
            "rl_environment_model_usd": model_rate,
        },
    )

    pv2_mod = types.ModuleType("ee.cloud.billing.pricing_v2")
    pv2_mod.load_catalog = lambda: catalog
    pv2_mod.V2_RETIRED_LEGACY_DIMENSIONS = frozenset({"voice_sim_minutes"})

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
        _install_fake_v2_billing(inner, org_plans={})
        assert real_billing.pricing_v2 is not real_pricing

    assert real_billing.pricing_v2 is real_pricing
    assert real_billing.billing_v2_views is real_views
    assert real_cloud.billing is real_billing


@pytest.mark.django_db
def test_provisional_batch_and_native_sim_usd_use_uniform_v2_simulation_pricing(
    monkeypatch, organization, workspace, user
):
    """Under Pricing V2, separate per-minute voice simulation pricing is retired:
    voice_sim_minutes resolves to $0 across Developer/Team/Business (never falling
    back to legacy tariffs), and hosted voice runs price uniformly via active
    sandbox compute ($0.0014/vCPU-hr + $0.0011/GiB-hr)."""
    from accounts.models import Organization, Workspace

    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)

    business_org = Organization.objects.create(
        name="Business Pricing Org",
        display_name="Business Pricing Org",
    )
    business_ws = Workspace.objects.create(
        name="Business Pricing WS",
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
        sandbox_vcpu_usd=0.0014,
        sandbox_ram_usd=0.0011,
        text_usd=0.000002,
    )

    assert harness_usage.dimension_unit_usd(
        "voice_sim_minutes", org_id=str(organization.id)
    ) == Decimal("0")
    assert harness_usage.dimension_unit_usd(
        "voice_sim_minutes", org_id=str(business_org.id)
    ) == Decimal("0")

    # 1 hour of 2 vCPU + 4 GiB RAM = 2 * $0.0014 + 4 * $0.0011 = $0.0072
    sandbox_runtime = {
        "billable_seconds": 3600,
        "billed_vcpus": 2,
        "billed_ram_gib": 4,
    }

    dev_job = HostedHarnessJob.no_workspace_objects.create(
        run_id=uuid.uuid4(),
        idempotency_key=f"dev-job-{uuid.uuid4()}",
        request_digest="sha256:dev",
        schema_version="1.0",
        seed=1,
        scenario_count=2,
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
                {"action": "text_call", "amount": 10000, "outcome": "completed"},
            ]
        },
        sandbox_runtime=sandbox_runtime,
    )

    biz_job = HostedHarnessJob.no_workspace_objects.create(
        run_id=uuid.uuid4(),
        idempotency_key=f"biz-job-{uuid.uuid4()}",
        request_digest="sha256:biz",
        schema_version="1.0",
        seed=2,
        scenario_count=2,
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
            "records": [{"action": "voice_call", "amount": 2, "outcome": "completed"}]
        },
        sandbox_runtime=sandbox_runtime,
    )

    # dev_job: 10,000 text tokens ($0.0200) + 1 hr sandbox ($0.0072) = $0.0272;
    # voice_call per-minute rate is $0 under V2.
    dev_usd, _ = harness_usage.provisional_sim_usd(dev_job)
    biz_usd, _ = harness_usage.provisional_sim_usd(biz_job)
    assert dev_usd == Decimal("0.0272")
    assert biz_usd == Decimal("0.0072")

    batch = harness_usage.provisional_sim_usd_batch([dev_job, biz_job])
    assert batch[dev_job.id][0] == Decimal("0.0272")
    assert batch[biz_job.id][0] == Decimal("0.0072")

    dev_rated = harness_usage.rated_run_cost(dev_job, provisional=True)
    biz_rated = harness_usage.rated_run_cost(biz_job, provisional=True)
    assert dev_rated["sim_only_usd"] == Decimal("0.0200")
    assert dev_rated["sandbox_usd"] == Decimal("0.0072")
    assert dev_rated["sim_usd"] == Decimal("0.0272")
    assert biz_rated["sim_only_usd"] == Decimal("0.0000")
    assert biz_rated["sim_usd"] == Decimal("0.0072")

    # Native voice execution tracks voice_sim_minutes telemetry AND prices its
    # simulator component provider cost (STT + LLM + TTS) as model credits under V2.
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
    assert native_usage["rl_environment_model_usd"] == Decimal("0.060000")
    assert native_usd == Decimal("0.0600")

    # Native voice call with measured STT + LLM + TTS breakdown prices exact component cost
    # and trips per-run max_credits enforcement on voice-only runs.
    measured_exec = TestExecution.no_workspace_objects.create(
        run_test=run_test,
        agent_definition=agent,
        status=TestExecution.ExecutionStatus.RUNNING,
        execution_metadata={
            harness_usage.NATIVE_RUN_BUDGET_KEY: {
                "max_credits": 0.05,
                "eval_cost_usd": "0.0000",
            }
        },
    )
    from simulate.services.voice_billing import SYSTEM_ENGINE_COSTS_METADATA_KEY

    CallExecution.no_workspace_objects.create(
        test_execution=measured_exec,
        scenario=scenario,
        phone_number="+15550001234",
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
        status=CallExecution.CallStatus.COMPLETED,
        duration_seconds=90,
        stt_cost_cents=2,
        llm_cost_cents=4,
        tts_cost_cents=2,
        cost_cents=8,
        call_metadata={SYSTEM_ENGINE_COSTS_METADATA_KEY: True},
        customer_cost_breakdown={
            "stt": {"cost": 3.00},
            "llm": {"cost": 4.99},
            "tts": {"cost": 2.00},
        },
    )
    measured_usd, measured_usage = harness_usage.native_sim_usd(measured_exec.id)
    assert measured_usage["voice_sim_minutes"] == Decimal("1.500000")
    assert measured_usage["rl_environment_model_usd"] == Decimal("0.080000")
    assert measured_usd == Decimal("0.0800")

    monkeypatch.setattr(harness_usage, "is_cloud_billing_active", lambda: True)
    run_decision = harness_usage.check_native_run_usage(measured_exec.id)
    assert run_decision["allowed"] is False
    assert run_decision["error_code"] == "RUN_CREDIT_LIMIT"
    assert run_decision["current_usage"] == 0.08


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
def test_check_harness_usage_and_run_limits_use_uniform_simulation_pricing(
    monkeypatch, organization, workspace, user
):
    """Voice simulation run limits and in-flight RUN_CREDIT_LIMIT checks stay
    priced under uniform sandbox compute pricing ($0.0014/vCPU-hr + $0.0011/GiB-hr)
    and enforce identically across Developer and Business plans."""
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
        sandbox_vcpu_usd=0.0014,
        sandbox_ram_usd=0.0011,
        text_usd=0.000002,
    )

    # Voice run limits must resolve cleanly even though voice_sim_minutes is $0.
    resolved_limit = harness_usage.resolve_run_limit(
        workspace.id,
        Decimal("10"),
        apply_policy=False,
        voice=True,
        org_id=str(organization.id),
    )
    assert resolved_limit == Decimal("10")

    # 12 hours of 2 vCPU + 4 GiB RAM = $0.0864 -> 0.09 credits ($1/credit).
    sandbox_runtime = {
        "billable_seconds": 12 * 3600,
        "billed_vcpus": 2,
        "billed_ram_gib": 4,
    }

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
        max_credits=Decimal("0.08"),
        payload={},
    )
    dev_attempt = HostedHarnessAttempt.no_workspace_objects.create(
        job=dev_job,
        attempt_number=1,
        expires_at=timezone.now() + timedelta(hours=1),
        usage_report={
            "records": [{"action": "voice_call", "amount": 2, "outcome": "completed"}]
        },
        sandbox_runtime=sandbox_runtime,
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
        max_credits=Decimal("0.08"),
        payload={},
    )
    biz_attempt = HostedHarnessAttempt.no_workspace_objects.create(
        job=biz_job,
        attempt_number=1,
        expires_at=timezone.now() + timedelta(hours=1),
        usage_report={
            "records": [{"action": "voice_call", "amount": 2, "outcome": "completed"}]
        },
        sandbox_runtime=sandbox_runtime,
    )

    dev_decision = harness_usage.check_harness_usage(dev_attempt, "voice_call")
    assert dev_decision["allowed"] is False
    assert dev_decision["error_code"] == "RUN_CREDIT_LIMIT"
    assert dev_decision["current_usage"] == 0.09

    biz_decision = harness_usage.check_harness_usage(biz_attempt, "voice_call")
    assert biz_decision["allowed"] is False
    assert biz_decision["error_code"] == "RUN_CREDIT_LIMIT"
    assert biz_decision["current_usage"] == 0.09

    # FA reports the catalog's text-token rate as listed.
    assert harness_usage.dimension_unit_usd(
        "text_sim_tokens", org_id=str(organization.id)
    ) == Decimal("0.000002")


def _set_v2_first(monkeypatch, answer):
    """The plan lookup of the installed billing answers with ``answer(org_id)``."""
    consumer_mod = types.ModuleType("ee.cloud.billing.consumer")
    consumer_mod._org_uses_v2_first = lambda org_id, *_args, **_kwargs: answer(org_id)
    monkeypatch.setattr(
        sys.modules["ee.cloud.billing"], "consumer", consumer_mod, raising=False
    )
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.consumer", consumer_mod)


@pytest.fixture
def long_text_run(monkeypatch, organization, workspace):
    """A running text job, limited to $0.25, whose sandbox has been up 6 hours."""
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(harness_usage, "is_cloud_billing_active", lambda: True)
    monkeypatch.setattr(
        harness_usage, "check_harness_action", lambda _org, _action: {"allowed": True}
    )
    monkeypatch.setattr(
        harness_usage,
        "_cancel_sandbox_workflow_after_credit_cap",
        lambda _job_id: None,
    )
    _install_fake_v2_billing(monkeypatch, org_plans={})
    job = HostedHarnessJob.no_workspace_objects.create(
        run_id=uuid.uuid4(),
        idempotency_key=f"long-text-{uuid.uuid4()}",
        request_digest="sha256:long-text",
        schema_version="1.0",
        seed=1,
        scenario_count=2,
        artifact_level="standard",
        max_artifact_bytes=1024 * 1024,
        deadline_at=timezone.now() + timedelta(hours=5),
        organization=organization,
        workspace=workspace,
        state=HostedHarnessJob.State.RUNNING,
        max_credits=Decimal("0.25"),
        payload={"max_turns": 200, "metadata": {"simulation_only": True}},
    )
    HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=1,
        expires_at=timezone.now() + timedelta(hours=5),
        usage_report={
            "records": [
                {"action": "text_call", "amount": 100000, "outcome": "completed"}
            ]
        },
        # 6 hours of 4 vCPU and 8 GiB are $0.0864, taking $0.20 of text over the cap.
        sandbox_runtime={
            "billable_seconds": 21600,
            "billed_vcpus": 4,
            "billed_ram_gib": 8,
        },
    )
    return job


@pytest.mark.django_db
def test_sandbox_time_uses_no_run_limit_on_a_plan_that_does_not_bill_it(
    monkeypatch, organization, long_text_run
):
    from simulate.selectors import run_cost

    _set_v2_first(monkeypatch, lambda _org_id: False)
    org_id = str(organization.id)
    text_usd = (
        Decimal(100000)
        * harness_usage.dimension_unit_usd("text_sim_tokens", org_id=org_id)
    ).quantize(Decimal("0.0001"))

    assert harness_usage.provisional_sim_usd(long_text_run)[0] == text_usd
    batch = harness_usage.provisional_sim_usd_batch([long_text_run])
    assert batch[long_text_run.id][0] == text_usd
    rated = harness_usage.rated_run_cost(long_text_run, provisional=True)
    assert (rated["sandbox_usd"], rated["sim_usd"]) == (Decimal("0.0000"), text_usd)

    monkeypatch.setattr(run_cost, "is_cloud_billing_active", lambda: True)
    detail = run_cost.run_cost_detail(long_text_run)
    sandbox = next(
        row for row in detail["by_action"] if row["action"] == "sandbox compute"
    )
    assert (sandbox["rate_credits"], sandbox["credits"]) == (0.0, 0.0)
    assert sandbox["memory_rate_credits"] == 0.0
    assert sandbox["memory_gib_hours"] == 48.0


@pytest.mark.django_db
def test_sandbox_compute_row_reports_vcpu_and_memory_on_pricing_v2(
    monkeypatch, long_text_run
):
    from simulate.selectors import run_cost

    _set_v2_first(monkeypatch, lambda _org_id: True)
    monkeypatch.setattr(run_cost, "is_cloud_billing_active", lambda: True)

    detail = run_cost.run_cost_detail(long_text_run)
    sandbox = next(
        row for row in detail["by_action"] if row["action"] == "sandbox compute"
    )
    assert sandbox["quantity"] == pytest.approx(24.0)
    assert sandbox["rate_credits"] == pytest.approx(0.0014)
    assert sandbox["memory_gib_hours"] == pytest.approx(48.0)
    assert sandbox["memory_rate_credits"] == pytest.approx(0.0011)
    assert sandbox["credits"] == pytest.approx(0.09)


@pytest.mark.django_db
def test_a_plan_without_sandbox_billing_stops_the_next_call_not_the_run(
    monkeypatch, long_text_run
):
    _set_v2_first(monkeypatch, lambda _org_id: False)
    # Evaluations alone reach the limit.
    long_text_run.fix_eval_cost_usd = Decimal("1.5000")
    long_text_run.save(update_fields=["fix_eval_cost_usd"])

    stopped = harness_usage._enforce_run_credit_cap_after_sandbox_tick(
        long_text_run.id, timezone.now()
    )

    long_text_run.refresh_from_db()
    assert stopped is False
    assert long_text_run.cancel_requested_at is None
    decision = harness_usage.check_harness_usage(
        long_text_run.attempts.get(), "text_call"
    )
    assert (decision["allowed"], decision["error_code"]) == (False, "RUN_CREDIT_LIMIT")


@pytest.mark.django_db
def test_sandbox_time_reaches_the_run_limit_on_pricing_v2(monkeypatch, long_text_run):
    _set_v2_first(monkeypatch, lambda _org_id: True)

    stopped = harness_usage._enforce_run_credit_cap_after_sandbox_tick(
        long_text_run.id, timezone.now()
    )

    long_text_run.refresh_from_db()
    assert stopped is True
    assert long_text_run.cancel_requested_at is not None


@pytest.mark.django_db
def test_a_run_is_not_stopped_while_its_plan_cannot_be_read(monkeypatch, long_text_run):
    def _unavailable(_org_id):
        raise RuntimeError("billing is restarting")

    _set_v2_first(monkeypatch, _unavailable)

    stopped = harness_usage._enforce_run_credit_cap_after_sandbox_tick(
        long_text_run.id, timezone.now()
    )

    long_text_run.refresh_from_db()
    assert stopped is False
    assert long_text_run.cancel_requested_at is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("pricing_v2", "hold"), [(False, Decimal("0.0200")), (True, Decimal("0.2000"))]
)
def test_the_evaluation_hold_grows_with_long_calls_on_pricing_v2_only(
    monkeypatch, settings, organization, workspace, long_text_run, pricing_v2, hold
):
    settings.AGENT_FIX_WORST_CASE_USD_PER_EVAL = "0.02"
    _set_v2_first(monkeypatch, lambda _org_id: pricing_v2)
    monkeypatch.setattr(
        "simulate.services.harness_evals.runnable_eval_config_ids",
        lambda _run_test_id: ["e1"],
    )
    long_text_run.run_test = RunTest.no_workspace_objects.create(
        organization=organization, workspace=workspace, name="Long calls"
    )

    assert harness_usage.pending_eval_hold_usd(long_text_run) == hold


@pytest.mark.django_db
def test_sandbox_time_costs_nothing_on_a_plan_whose_invoice_has_no_line_for_it(
    monkeypatch, organization, workspace
):
    """A legacy V1 paid plan is not invoiced for sandbox time, so that time never uses
    up a run limit, stops a run or enters the stored cost Epoch spend is built from.
    The same run on a V2 plan is priced, and reaches the same limit."""
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(harness_usage, "is_cloud_billing_active", lambda: True)
    monkeypatch.setattr(
        harness_usage,
        "check_harness_action",
        lambda _org_id, _action: {"allowed": True},
    )
    monkeypatch.setattr(
        harness_usage,
        "pending_eval_hold_usd",
        lambda _job, **_kwargs: Decimal("0.0000"),
    )
    legacy_config = SimpleNamespace(
        get_pricing_tiers=lambda dimension: (
            [SimpleNamespace(price_per_unit=Decimal("0.000002"))]
            if dimension == "text_sim_tokens"
            else []
        )
    )
    monkeypatch.setattr(
        "ee.usage.services.config.BillingConfig.get", lambda: legacy_config
    )
    _install_fake_v2_billing(monkeypatch, org_plans={str(organization.id): "business"})
    on_v2_plan = False
    _set_v2_first(monkeypatch, lambda _org_id: on_v2_plan)

    job = HostedHarnessJob.no_workspace_objects.create(
        run_id=uuid.uuid4(),
        idempotency_key=f"legacy-plan-{uuid.uuid4()}",
        request_digest="sha256:legacy-plan",
        schema_version="1.0",
        seed=1,
        scenario_count=2,
        artifact_level="standard",
        max_artifact_bytes=1024 * 1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        organization=organization,
        workspace=workspace,
        state=HostedHarnessJob.State.RUNNING,
        max_credits=Decimal("0.03"),
        payload={},
    )
    # 10,000 text tokens = $0.0200; 3 hours of 2 vCPU + 4 GiB RAM = $0.0216 on V2.
    attempt = HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=1,
        expires_at=timezone.now() + timedelta(hours=1),
        usage_report={
            "records": [
                {"action": "text_call", "amount": 10000, "outcome": "completed"}
            ]
        },
        sandbox_runtime={
            "billable_seconds": 10800,
            "billed_vcpus": 2,
            "billed_ram_gib": 4,
        },
    )

    usd, usage = harness_usage.provisional_sim_usd(job)
    assert usd == Decimal("0.0200")
    # The time is still measured and shown.
    assert usage["sandbox_vcpu_hours"] == Decimal("6")
    assert harness_usage.provisional_sim_usd_batch([job])[job.id][0] == Decimal(
        "0.0200"
    )
    assert harness_usage.rated_run_cost(job, provisional=True)["sandbox_usd"] == 0
    assert harness_usage.check_harness_usage(attempt, "text_call")["allowed"] is True
    assert (
        harness_usage._enforce_run_credit_cap_after_sandbox_tick(job.id, timezone.now())
        is False
    )
    job.refresh_from_db()
    assert job.cancel_requested_at is None

    on_v2_plan = True
    assert harness_usage.provisional_sim_usd(job)[0] == Decimal("0.0416")
    assert harness_usage.provisional_sim_usd_batch([job])[job.id][0] == Decimal(
        "0.0416"
    )
    decision = harness_usage.check_harness_usage(attempt, "text_call")
    assert decision["error_code"] == "RUN_CREDIT_LIMIT"


@pytest.mark.django_db
def test_run_cost_and_native_run_budget_forward_org_id(
    monkeypatch, organization, workspace, user
):
    """run_cost.estimate_run and native_run_budget._native_spent_credits forward
    org_id through dimension_unit_usd / native_sim_usd, and voice run estimates
    fall back to uniform sandbox compute pricing when voice_sim_minutes is $0."""
    from simulate.selectors import run_cost
    from simulate.services import native_run_budget

    seen_calls: list[tuple[str, str | None]] = []

    def _capture_unit_usd(dimension: str, *, org_id: str | None = None, config=None):
        seen_calls.append((dimension, org_id))
        if dimension == "voice_sim_minutes":
            return Decimal("0")
        if dimension == "rl_environment_model_usd":
            return Decimal("1")
        return Decimal("0")

    monkeypatch.setattr(run_cost, "is_cloud_billing_active", lambda: True)
    monkeypatch.setattr(run_cost, "workspace_max_run_credits", lambda _ws: None)
    monkeypatch.setattr(harness_usage, "dimension_unit_usd", _capture_unit_usd)

    env = SimpleNamespace(
        id=uuid.uuid4(),
        workspace_id=workspace.id,
        organization_id=organization.id,
    )
    est = run_cost.estimate_run(env, calls=1, voice=True)
    assert est["reason"] == "no_history"
    assert seen_calls == [
        ("voice_sim_minutes", str(organization.id)),
        ("rl_environment_model_usd", str(organization.id)),
    ]

    native_calls: list[tuple[object, str | None]] = []

    def _capture_native_sim_usd(
        execution_id, *, org_id: str | None = None, config=None
    ):
        native_calls.append((execution_id, org_id))
        return Decimal("0.1200"), {
            "voice_sim_minutes": Decimal("2"),
            "rl_environment_model_usd": Decimal("0.120000"),
        }

    monkeypatch.setattr(native_run_budget, "native_sim_usd", _capture_native_sim_usd)
    spent = native_run_budget._native_spent_credits(
        uuid.uuid4(), {"eval_cost_usd": "0"}, org_id=str(organization.id)
    )
    assert spent == 0.12
    assert native_calls[0][1] == str(organization.id)


def test_v2_rate_is_not_guessed_when_the_plan_cannot_be_read(monkeypatch):
    """A failed plan lookup raises; the Developer rate would misstate the spend."""

    def unavailable(_org):
        raise RuntimeError("billing database unavailable")

    rate = SimpleNamespace(plan_usd={"developer": "0.10", "scale": "0.05"}, usd=None)
    pv2_mod = types.ModuleType("ee.cloud.billing.pricing_v2")
    pv2_mod.load_catalog = lambda: SimpleNamespace(
        usage_rates={"simulate_text_tokens": rate}
    )
    views_mod = types.ModuleType("ee.cloud.billing.billing_v2_views")
    views_mod._subscription = unavailable
    billing_pkg = types.ModuleType("ee.cloud.billing")
    billing_pkg.pricing_v2 = pv2_mod
    billing_pkg.billing_v2_views = views_mod
    cloud_pkg = types.ModuleType("ee.cloud")
    cloud_pkg.billing = billing_pkg
    monkeypatch.setitem(sys.modules, "ee.cloud", cloud_pkg)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing", billing_pkg)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.pricing_v2", pv2_mod)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.billing_v2_views", views_mod)
    monkeypatch.setattr(harness_usage, "_org_uses_v2_pricing", lambda _org_id: True)
    monkeypatch.setattr(
        "accounts.models.organization.Organization.objects",
        SimpleNamespace(
            filter=lambda **_: SimpleNamespace(first=lambda: SimpleNamespace(id="org"))
        ),
    )

    with pytest.raises(RuntimeError, match="billing database unavailable"):
        harness_usage._v2_dimension_unit_usd("text_sim_tokens", org_id="org")

    # Without the Cloud billing views, as in OSS, the list rate stands.
    monkeypatch.delattr(billing_pkg, "billing_v2_views")
    monkeypatch.delitem(sys.modules, "ee.cloud.billing.billing_v2_views")
    assert harness_usage._v2_dimension_unit_usd(
        "text_sim_tokens", org_id="org"
    ) == Decimal("0.10")
