"""End-to-end PG16 tests for Pricing V2 metering, sandbox sizing, per-run caps,
unknown-model eval handling, per-second voice billing, contract retention, and MCP usage."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from django.db import DatabaseError, transaction
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from ee.usage.models.custom_billing import (
    ContractStatusChoices,
    OrganizationBillingContract,
)
from ee.usage.schemas.event_types import V2BillingEventType
from ee.usage.services import retention_policy as retention_svc
from simulate.models import (
    CallExecution,
    HostedHarnessAttempt,
    HostedHarnessJob,
    RunTest,
    Scenarios,
    TestExecution,
)
from simulate.selectors.run_cost import _hosted_job_cost
from simulate.serializers.harness_job import HarnessRuntimeSerializer
from simulate.services import harness_usage
from simulate.services.harness_capacity import configured_capacity


def _make_org_ws(name: str = "BillingSafetyOrg"):
    from django.contrib.auth import get_user_model

    User = get_user_model()
    org = Organization.objects.create(name=f"{name}-{uuid4().hex[:6]}")
    user = User.objects.create(
        email=f"billing-{uuid4().hex[:8]}@example.com",
        name="Test User",
        organization=org,
    )
    ws = Workspace.objects.create(organization=org, name="Default", created_by=user)
    return org, ws


def _make_hosted_job(org, ws, *, payload=None, max_credits=None):
    return HostedHarnessJob.no_workspace_objects.create(
        run_id=uuid4(),
        idempotency_key=f"safety-{uuid4()}",
        request_digest="sha256:safety-test",
        schema_version="1.0",
        seed=1,
        scenario_count=1,
        artifact_level="standard",
        max_artifact_bytes=1024 * 1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        organization=org,
        workspace=ws,
        state=HostedHarnessJob.State.RUNNING,
        payload=payload
        if payload is not None
        else {"metadata": {"simulation_only": True}},
        max_credits=max_credits,
    )


@pytest.mark.django_db
class TestActualSandboxSizingAndComputeCap:
    def test_default_profile_and_clamped_sandbox_sizes_meter_actual_launched_capacity(
        self, monkeypatch
    ):
        """Hosted sandbox metering uses actual launched vCPU/RAM (default 4/8, profile,
        or clamped), never the hardcoded 2 vCPU / 4 GiB fallback."""
        org, ws = _make_org_ws("SandboxSizing")
        monkeypatch.setattr(harness_usage, "is_cloud_billing_active", lambda: True)
        monkeypatch.setattr(harness_usage, "is_oss", lambda: False)

        # 1) Default HarnessRuntimeSerializer payload -> 4 vCPU / 8192 MB (8 GiB)
        s_default = HarnessRuntimeSerializer(data={})
        assert s_default.is_valid(), s_default.errors
        cap_default = configured_capacity({"runtime": s_default.validated_data})
        assert cap_default.cpu_units == 4
        assert cap_default.memory_mb == 8192

        job_default = _make_hosted_job(
            org,
            ws,
            payload={
                "runtime": s_default.validated_data,
                "metadata": {"simulation_only": True},
            },
        )
        attempt_default = HostedHarnessAttempt.no_workspace_objects.create(
            job=job_default,
            attempt_number=1,
            expires_at=timezone.now() + timedelta(hours=1),
            state=HostedHarnessAttempt.State.RUNNING,
        )

        t0 = datetime(2026, 12, 12, 10, 0, 0, tzinfo=UTC)
        t1 = t0 + timedelta(seconds=60)
        emitted = []

        def _capture(ev):
            emitted.append(ev)
            return True

        with (
            patch.object(
                harness_usage.transaction, "on_commit", side_effect=lambda fn: fn()
            ),
            patch("ee.usage.services.emitter.emit", side_effect=_capture),
        ):
            with patch.object(harness_usage.timezone, "now", return_value=t0):
                harness_usage.record_sandbox_runtime(
                    attempt_default,
                    started=True,
                    vcpus=cap_default.cpu_units,
                    ram_gib=Decimal(cap_default.memory_mb) / Decimal(1024),
                    ttl_seconds=3600,
                )
            attempt_default.refresh_from_db()
            assert attempt_default.sandbox_runtime["billed_vcpus"] == 4.0
            assert attempt_default.sandbox_runtime["billed_ram_gib"] == 8.0

            # Poll tick reuses persisted 4 vCPU / 8 GiB without caller passing size again
            with patch.object(harness_usage.timezone, "now", return_value=t1):
                harness_usage.record_sandbox_runtime(attempt_default)

        assert len(emitted) == 2
        assert emitted[0].event_type == V2BillingEventType.SANDBOX_VCPU_SECONDS.value
        assert emitted[0].amount == 240.0  # 60s * 4 vCPU (NOT 120!)
        assert emitted[1].event_type == V2BillingEventType.SANDBOX_RAM_GIB_SECONDS.value
        assert emitted[1].amount == 480.0  # 60s * 8 GiB (NOT 240!)

        # 2) Clamped / custom shape passed at launch (e.g. 6 vCPU / 12288 MB = 12 GiB)
        job_custom = _make_hosted_job(
            org,
            ws,
            payload={
                "runtime": {"cpu_units": 6, "memory_mb": 12288},
                "metadata": {"simulation_only": True},
            },
        )
        attempt_custom = HostedHarnessAttempt.no_workspace_objects.create(
            job=job_custom,
            attempt_number=1,
            expires_at=timezone.now() + timedelta(hours=1),
            state=HostedHarnessAttempt.State.RUNNING,
        )
        emitted.clear()
        with (
            patch.object(
                harness_usage.transaction, "on_commit", side_effect=lambda fn: fn()
            ),
            patch("ee.usage.services.emitter.emit", side_effect=_capture),
        ):
            with patch.object(harness_usage.timezone, "now", return_value=t0):
                harness_usage.record_sandbox_runtime(
                    attempt_custom,
                    started=True,
                    vcpus=6,
                    ram_gib=Decimal(12288) / Decimal(1024),
                    ttl_seconds=3600,
                )
            with patch.object(harness_usage.timezone, "now", return_value=t1):
                harness_usage.record_sandbox_runtime(attempt_custom, final=True)
        assert emitted[0].amount == 360.0  # 60s * 6 vCPU
        assert emitted[1].amount == 720.0  # 60s * 12 GiB

    def test_sandbox_compute_enforces_max_credits_cap_and_matches_final_and_drawer(
        self, monkeypatch
    ):
        """A compute-heavy run with zero tokens is stopped at max_credits, and
        final_usd, run_cost API, and the 'sandbox compute' by_action row agree."""
        org, ws = _make_org_ws("SandboxCap")
        from simulate.selectors import run_cost as run_cost_sel

        rates = {
            "sandbox_vcpu_hours": Decimal("0.048"),
            "sandbox_ram_gib_hours": Decimal("0.015"),
            "text_sim_tokens": Decimal("0.000002"),
            "voice_sim_minutes": Decimal("0.25"),
        }
        monkeypatch.setattr(harness_usage, "is_cloud_billing_active", lambda: True)
        monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
        monkeypatch.setattr(
            harness_usage, "dimension_unit_usd", lambda dim, **kw: rates[dim]
        )
        monkeypatch.setattr(run_cost_sel, "is_cloud_billing_active", lambda: True)
        monkeypatch.setattr(
            run_cost_sel, "dimension_unit_usd", lambda dim, **kw: rates[dim]
        )

        # 4 vCPU + 8 GiB for 1 hour = 4*0.048 + 8*0.015 = $0.312 = 31.20 credits.
        # With max_credits=20, 1 hour of compute alone MUST trip the cap!
        job = _make_hosted_job(
            org, ws, payload={"metadata": {"simulation_only": True}}, max_credits=20
        )
        attempt = HostedHarnessAttempt.no_workspace_objects.create(
            job=job,
            attempt_number=1,
            expires_at=timezone.now() + timedelta(hours=1),
            state=HostedHarnessAttempt.State.RUNNING,
        )
        t0 = datetime(2026, 12, 12, 10, 0, 0, tzinfo=UTC)
        t1 = t0 + timedelta(seconds=3600)

        with (
            patch.object(
                harness_usage.transaction, "on_commit", side_effect=lambda fn: fn()
            ),
            patch("ee.usage.services.emitter.emit", return_value=True),
            patch(
                "simulate.temporal.client.cancel_hosted_harness_gateway_workflow"
            ) as mock_cancel_wf,
        ):
            with patch.object(harness_usage.timezone, "now", return_value=t0):
                harness_usage.record_sandbox_runtime(
                    attempt, started=True, vcpus=4, ram_gib=8, ttl_seconds=7200
                )
            with patch.object(harness_usage.timezone, "now", return_value=t1):
                harness_usage.record_sandbox_runtime(attempt)

        from simulate.services.hosted_harness import (
            RUN_CREDIT_LIMIT_CANCEL_REASON,
            validate_cancellation_reason,
        )

        job.refresh_from_db()
        assert job.limit_reached_at is not None
        assert job.cancel_requested_at is not None
        assert job.cancel_reason == RUN_CREDIT_LIMIT_CANCEL_REASON
        validate_cancellation_reason(job.cancel_reason)
        mock_cancel_wf.assert_called_once_with(str(job.id))
        assert (
            job.payload["metadata"]["usage_limit"]["error_code"] == "RUN_CREDIT_LIMIT"
        )

        # Verify shared rated_run_cost, _compute_run_sim_usd, and run_cost API drawer all agree
        rated = harness_usage.rated_run_cost(job)
        assert rated["sandbox_usd"] == Decimal("0.3120")
        assert harness_usage._compute_run_sim_usd(job) == Decimal("0.3120")

        cost_payload = _hosted_job_cost(job, include_detail=True)
        assert cost_payload["credits"] == pytest.approx(31.2)
        actions = {row["action"]: row for row in cost_payload["by_action"]}
        assert "sandbox compute" in actions
        assert actions["sandbox compute"]["credits"] == pytest.approx(31.2)
        assert actions["sandbox compute"]["quantity"] == pytest.approx(4.0)
        assert actions["simulation"]["credits"] == pytest.approx(0.0)

    def test_sandbox_credit_cap_falls_back_to_gateway_cancel_when_workflow_signal_fails(
        self, monkeypatch
    ):
        """If Temporal cancel signal fails when sandbox compute hits max_credits,
        the cap enforcer falls back to HostedHarnessGateway(require_provider=False).cancel."""
        org, ws = _make_org_ws("SandboxCapFallback")
        rates = {
            "sandbox_vcpu_hours": Decimal("0.048"),
            "sandbox_ram_gib_hours": Decimal("0.015"),
            "text_sim_tokens": Decimal("0.000002"),
            "voice_sim_minutes": Decimal("0.25"),
        }
        monkeypatch.setattr(harness_usage, "is_cloud_billing_active", lambda: True)
        monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
        monkeypatch.setattr(
            harness_usage, "dimension_unit_usd", lambda dim, **kw: rates[dim]
        )

        job = _make_hosted_job(
            org, ws, payload={"metadata": {"simulation_only": True}}, max_credits=20
        )
        attempt = HostedHarnessAttempt.no_workspace_objects.create(
            job=job,
            attempt_number=1,
            expires_at=timezone.now() + timedelta(hours=1),
            state=HostedHarnessAttempt.State.RUNNING,
        )
        t0 = datetime(2026, 12, 12, 10, 0, 0, tzinfo=UTC)
        t1 = t0 + timedelta(seconds=3600)

        with (
            patch.object(
                harness_usage.transaction, "on_commit", side_effect=lambda fn: fn()
            ),
            patch("ee.usage.services.emitter.emit", return_value=True),
            patch(
                "simulate.temporal.client.cancel_hosted_harness_gateway_workflow",
                side_effect=RuntimeError("temporal unreachable"),
            ),
            patch(
                "simulate.services.hosted_harness_gateway.HostedHarnessGateway.cancel"
            ) as mock_gw_cancel,
        ):
            with patch.object(harness_usage.timezone, "now", return_value=t0):
                harness_usage.record_sandbox_runtime(
                    attempt, started=True, vcpus=4, ram_gib=8, ttl_seconds=7200
                )
            with patch.object(harness_usage.timezone, "now", return_value=t1):
                harness_usage.record_sandbox_runtime(attempt)

        mock_gw_cancel.assert_called_once()
        cancel_args, cancel_kwargs = mock_gw_cancel.call_args
        assert str(cancel_args[0].id) == str(job.id)
        assert cancel_kwargs.get("reason") == "credit_limit"


@pytest.mark.django_db
class TestSandboxActiveTimeAndCommitSafety:
    def test_expired_sandbox_and_lost_workflow_clamped_and_infra_failure_unbilled(
        self, monkeypatch
    ):
        """Delayed cleanup 24h after last poll or after TTL never bills unverified lag,
        and platform/infra failure teardown bills $0."""
        org, ws = _make_org_ws("SandboxClamp")
        monkeypatch.setattr(harness_usage, "is_cloud_billing_active", lambda: True)
        monkeypatch.setattr(harness_usage, "is_oss", lambda: False)

        job = _make_hosted_job(org, ws)
        attempt = HostedHarnessAttempt.no_workspace_objects.create(
            job=job,
            attempt_number=1,
            expires_at=timezone.now() + timedelta(hours=1),
            state=HostedHarnessAttempt.State.RUNNING,
        )
        t0 = datetime(2026, 12, 12, 10, 0, 0, tzinfo=UTC)
        t_poll = t0 + timedelta(seconds=300)
        t_24h_later = t0 + timedelta(hours=24)
        emitted = []

        def _capture(ev):
            emitted.append(ev)
            return True

        with (
            patch.object(
                harness_usage.transaction, "on_commit", side_effect=lambda fn: fn()
            ),
            patch("ee.usage.services.emitter.emit", side_effect=_capture),
        ):
            with patch.object(harness_usage.timezone, "now", return_value=t0):
                harness_usage.record_sandbox_runtime(
                    attempt, started=True, vcpus=4, ram_gib=8, ttl_seconds=600
                )
            with patch.object(harness_usage.timezone, "now", return_value=t_poll):
                harness_usage.record_sandbox_runtime(attempt)
            # Cleanup arrives 24h later -> clamped to min(t0+600s, t_poll+120s) = 420s total!
            with patch.object(harness_usage.timezone, "now", return_value=t_24h_later):
                harness_usage.record_sandbox_runtime(attempt, final=True)

        attempt.refresh_from_db()
        assert attempt.sandbox_runtime["billable_seconds"] == pytest.approx(420.0)
        total_vcpu_s = sum(
            e.amount for e in emitted if e.event_type == "sandbox_vcpu_seconds"
        )
        assert total_vcpu_s == pytest.approx(420.0 * 4)

        # Platform/infra failure teardown bills $0 delta when provenance is platform-verified
        attempt_infra = HostedHarnessAttempt.no_workspace_objects.create(
            job=job,
            attempt_number=2,
            expires_at=timezone.now() + timedelta(hours=1),
            state=HostedHarnessAttempt.State.FAILED,
            terminal_failure={
                "domain": "platform",
                "evidence_source": "platform",
                "reason": "provider_timeout",
            },
        )
        emitted.clear()
        with (
            patch.object(
                harness_usage.transaction, "on_commit", side_effect=lambda fn: fn()
            ),
            patch("ee.usage.services.emitter.emit", side_effect=_capture),
        ):
            with patch.object(harness_usage.timezone, "now", return_value=t0):
                harness_usage.record_sandbox_runtime(
                    attempt_infra, started=True, vcpus=4, ram_gib=8, ttl_seconds=600
                )
            with patch.object(
                harness_usage.timezone, "now", return_value=t0 + timedelta(seconds=90)
            ):
                harness_usage.record_sandbox_runtime(attempt_infra, final=True)
        assert emitted == []

    def test_sandbox_emit_waits_for_commit_and_does_not_advance_watermark_on_emit_failure(
        self, monkeypatch
    ):
        """A rolled-back outer transaction emits 0 sandbox events; and when emit() returns
        False, billed_seconds stays at 0 until replay succeeds with the same interval IDs."""
        org, ws = _make_org_ws("SandboxTx")
        monkeypatch.setattr(harness_usage, "is_cloud_billing_active", lambda: True)
        monkeypatch.setattr(harness_usage, "is_oss", lambda: False)

        job = _make_hosted_job(org, ws)
        attempt = HostedHarnessAttempt.no_workspace_objects.create(
            job=job,
            attempt_number=1,
            expires_at=timezone.now() + timedelta(hours=1),
            state=HostedHarnessAttempt.State.RUNNING,
        )
        t0 = datetime(2026, 12, 12, 10, 0, 0, tzinfo=UTC)
        t1 = t0 + timedelta(seconds=60)
        with patch.object(harness_usage.timezone, "now", return_value=t0):
            harness_usage.record_sandbox_runtime(
                attempt, started=True, vcpus=4, ram_gib=8, ttl_seconds=600
            )

        # 1) Rollback inside outer transaction -> 0 Redis emits!
        emitted = []
        with patch(
            "ee.usage.services.emitter.emit",
            side_effect=lambda ev: (emitted.append(ev), True)[1],
        ):
            with pytest.raises(RuntimeError, match="force_rollback"):
                with transaction.atomic():
                    with patch.object(harness_usage.timezone, "now", return_value=t1):
                        harness_usage.record_sandbox_runtime(attempt, final=True)
                    raise RuntimeError("force_rollback")
        assert emitted == []

        # 2) Emit returns False (Redis down / disabled) -> watermark stays 0 & pending retained
        with (
            patch.object(
                harness_usage.transaction, "on_commit", side_effect=lambda fn: fn()
            ),
            patch("ee.usage.services.emitter.emit", return_value=False),
        ):
            with patch.object(harness_usage.timezone, "now", return_value=t1):
                harness_usage.record_sandbox_runtime(attempt, final=True)

        attempt.refresh_from_db()
        assert float(attempt.sandbox_runtime.get("billed_seconds") or 0) == 0.0
        assert len(attempt.sandbox_runtime.get("pending_billing_intervals") or []) == 1

        # 3) Replay flushes the pending interval with deterministic interval-boundary IDs
        replayed = []
        with patch(
            "ee.usage.services.emitter.emit",
            side_effect=lambda ev: (replayed.append(ev), True)[1],
        ):
            flushed = harness_usage.flush_pending_sandbox_runtime_events(attempt.id)
        assert flushed == 1
        assert len(replayed) == 2
        attempt.refresh_from_db()
        assert attempt.sandbox_runtime["billed_seconds"] == pytest.approx(60.0)
        assert attempt.sandbox_runtime["pending_billing_intervals"] == []


@pytest.mark.django_db
class TestVoicePerSecondBillingAndTextDedup:
    @pytest.mark.parametrize(
        "duration_s,expected_billable_s,team_usd,biz_usd",
        [
            (1, 10, Decimal("0.0417"), Decimal("0.0333")),
            (10, 10, Decimal("0.0417"), Decimal("0.0333")),
            (11, 11, Decimal("0.0458"), Decimal("0.0367")),
            (59, 59, Decimal("0.2458"), Decimal("0.1967")),
            (60, 60, Decimal("0.2500"), Decimal("0.2000")),
            (61, 61, Decimal("0.2542"), Decimal("0.2033")),
        ],
    )
    def test_voice_billable_seconds_and_native_sim_usd_boundaries(
        self, monkeypatch, duration_s, expected_billable_s, team_usd, biz_usd
    ):
        assert harness_usage.voice_billable_seconds(duration_s) == expected_billable_s
        mins = harness_usage.voice_billable_minutes(duration_s)
        assert (mins * Decimal("0.25")).quantize(Decimal("0.0001")) == team_usd
        assert (mins * Decimal("0.20")).quantize(Decimal("0.0001")) == biz_usd

        # Verify native_sim_usd agrees end-to-end
        org, ws = _make_org_ws("VoiceSec")
        run_test = RunTest.no_workspace_objects.create(
            organization=org, workspace=ws, name="VoiceSecRun"
        )
        scenario = Scenarios.no_workspace_objects.create(
            organization=org,
            workspace=ws,
            name="S",
            description="S",
            status="Completed",
        )
        ex = TestExecution.no_workspace_objects.create(
            run_test=run_test, status=TestExecution.ExecutionStatus.RUNNING
        )
        CallExecution.no_workspace_objects.create(
            test_execution=ex,
            scenario=scenario,
            phone_number="+15550009999",
            simulation_call_type=CallExecution.SimulationCallType.VOICE,
            status=CallExecution.CallStatus.COMPLETED,
            duration_seconds=duration_s,
        )
        monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
        monkeypatch.setattr(
            harness_usage, "dimension_unit_usd", lambda dim, **kw: Decimal("0.25")
        )
        usd_team, usage = harness_usage.native_sim_usd(ex.id)
        assert usd_team == team_usd
        assert usage["voice_sim_minutes"] == mins

    def test_voice_large_never_bills_transcript_length_estimates(self):
        from ee.voice.temporal.activities.voice_large import _resolve_text_call_tokens

        fake_call = SimpleNamespace(
            llm_usage=None,
            metadata={},
            transcript="hello world " * 100,
        )
        assert _resolve_text_call_tokens(fake_call) == 0


@pytest.mark.django_db
class TestContractRetentionConsistencyAndMcpUsageAndGuards:
    def test_contract_retention_consistent_across_summary_preview_apply_and_enforce(
        self,
    ):
        """Per-stream contract retention (e.g. traces=365) is consistent across summary,
        preview, apply (shortening requires confirmation + 7-day grace), and enforcement."""
        org, _ws = _make_org_ws("RetentionContract")
        # Active enterprise contract with per-stream retention overrides (365d traces, 180d gateway_logs)
        OrganizationBillingContract.objects.create(
            organization=org,
            plan_key="enterprise",
            status=ContractStatusChoices.ACTIVE,
            contract_start_date=date.today() - timedelta(days=2),
            contract_end_date=date.today() + timedelta(days=360),
            observe_retention_days=365,
            extra_limits={"retention_days": {"traces": 365, "gateway_logs": 180}},
        )

        with patch.object(
            retention_svc, "_retention_deletion_worker_available", return_value=True
        ):
            # 1) Enforcement orders by -contract_start_date -> 365 traces, 180 gateway_logs
            assert (
                retention_svc.get_effective_retention_days(str(org.pk), "traces") == 365
            )
            assert (
                retention_svc.get_effective_retention_days(str(org.pk), "gateway_logs")
                == 180
            )

            # 2) Summary shows traces=365 and gateway_logs=180
            summary = retention_svc.get_org_retention_summary(org)
            by_dt = {row["data_type"]: row for row in summary["data_types"]}
            assert by_dt["traces"]["days"] == 365
            assert by_dt["traces"]["included_days"] == 365
            assert by_dt["gateway_logs"]["days"] == 180
            assert by_dt["gateway_logs"]["included_days"] == 180

            # 3) Shortening traces from 365 -> 270 without confirmation MUST be refused
            with pytest.raises(retention_svc.RetentionPolicyError) as exc_info:
                retention_svc.apply_retention_change(
                    org, {"retention_days": {"traces": 270}}
                )
            assert exc_info.value.code == "shortening_confirmation_required"

            # 4) Confirmed shortening schedules 7-day grace while keeping 365 active
            retention_svc.apply_retention_change(
                org,
                {"retention_days": {"traces": 270}, "confirm_shortening": True},
            )
            assert (
                retention_svc.get_effective_retention_days(str(org.pk), "traces") == 365
            )

    def test_v2_dimension_unit_usd_catches_database_error_safely(self, monkeypatch):
        """Transient DatabaseError during V2 plan lookup must not fail admission/estimates."""
        import sys
        import types

        pv2_mod = types.ModuleType("ee.cloud.billing.pricing_v2")
        pv2_mod.load_catalog = lambda: SimpleNamespace(
            usage_rates={
                "voice_sim_minutes": SimpleNamespace(
                    plan_usd={
                        "developer": Decimal("0.25"),
                        "business": Decimal("0.20"),
                    },
                    usd=Decimal("0.25"),
                    tiers=[],
                )
            }
        )
        bvv_mod = types.ModuleType("ee.cloud.billing.billing_v2_views")
        bvv_mod._subscription = MagicMock(side_effect=DatabaseError("pg down"))
        bvv_mod.state_for = MagicMock()

        monkeypatch.setitem(sys.modules, "ee.cloud", types.ModuleType("ee.cloud"))
        monkeypatch.setitem(
            sys.modules, "ee.cloud.billing", types.ModuleType("ee.cloud.billing")
        )
        monkeypatch.setitem(sys.modules, "ee.cloud.billing.pricing_v2", pv2_mod)
        monkeypatch.setitem(sys.modules, "ee.cloud.billing.billing_v2_views", bvv_mod)
        sys.modules["ee.cloud.billing"].pricing_v2 = pv2_mod
        sys.modules["ee.cloud.billing"].billing_v2_views = bvv_mod

        org, _ws = _make_org_ws("PlanLookupErr")
        rate = harness_usage._v2_dimension_unit_usd(
            "voice_sim_minutes", org_id=str(org.id)
        )
        assert rate == Decimal("0.25")

    def test_turing_client_and_log_ingestion_handle_none_costs_without_typeerror(self):
        from ee.turing.client import TuringClient

        client = TuringClient.__new__(TuringClient)
        client._usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        client._cost = {"prompt_cost": 0.0, "completion_cost": 0.0, "total_cost": 0.0}
        fake_llm = SimpleNamespace(
            token_usage={
                "prompt_tokens": 10,
                "completion_tokens": 5,
                "total_tokens": 15,
            },
            cost={
                "prompt_cost": None,
                "completion_cost": None,
                "total_cost": None,
                "pricing_source": "unknown",
            },
        )
        client._accumulate_usage(fake_llm)
        assert client._cost["total_cost"] == 0.0
        assert client._usage["total_tokens"] == 15


@pytest.mark.django_db
class TestMcpUsageAndUnknownModelEvalPaths:
    def test_mcp_record_usage_skips_errors_and_defers_emit_until_commit(self):
        from mcp_server.models import MCPConnection, MCPSession, MCPUsageRecord
        from mcp_server.usage_helpers import record_usage

        org, ws = _make_org_ws("McpUsage")
        user = ws.created_by
        conn = MCPConnection.objects.create(
            organization=org,
            workspace=ws,
            user=user,
            connection_mode="stdio",
        )
        session = MCPSession.objects.create(
            connection=conn,
            organization=org,
            workspace=ws,
            user=user,
        )
        emitted = []
        with (
            patch(
                "ee.usage.services.emitter.emit",
                side_effect=lambda ev: (emitted.append(ev), True)[1],
            ),
            patch("django.db.transaction.on_commit", side_effect=lambda fn: fn()),
        ):
            # Error status must NOT emit billable MCP call
            record_usage(
                session, "search", "observe", {}, "error", "Tool execution failed", 12
            )
            assert emitted == []

            # Success status emits 1 event via on_commit
            record_usage(session, "search", "observe", {}, "success", "", 8)
            assert len(emitted) == 1
            assert emitted[0].event_type == V2BillingEventType.MCP_BYO_CALLS.value
            assert emitted[0].amount == 1

        # Rollback inside transaction.atomic() must NOT emit
        emitted.clear()
        with patch(
            "ee.usage.services.emitter.emit",
            side_effect=lambda ev: (emitted.append(ev), True)[1],
        ):
            with pytest.raises(RuntimeError, match="mcp_rollback"):
                with transaction.atomic():
                    record_usage(session, "search", "observe", {}, "success", "", 5)
                    raise RuntimeError("mcp_rollback")
        assert emitted == []
        assert MCPUsageRecord.objects.filter(session=session).count() == 2

    def test_tracer_eval_unknown_model_none_cost_emits_event_without_typeerror(self):
        from tracer.utils.eval import _emit_eval_billing

        fake_cfg = SimpleNamespace(model="custom-byok-unlisted")
        fake_res = SimpleNamespace(
            cost={"total_cost": None, "pricing_source": "unknown"},
            token_usage={"prompt_tokens": 100, "completion_tokens": 20},
            evaluator=None,
            model_used="custom-byok-unlisted",
        )
        fake_bcfg = SimpleNamespace(
            get_eval_per_run_fee=lambda: 0.0005,
            calculate_ai_credits=lambda usd: float(usd) * 100,
        )
        emitted = []
        with (
            patch("tracer.utils.eval._emit_jev_usage", return_value=False),
            patch("ee.usage.services.config.BillingConfig.get", return_value=fake_bcfg),
            patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
        ):
            _emit_eval_billing(
                org_id="org-unk",
                ws_id="ws-1",
                api_call_type="turing_large_evaluator",
                custom_eval_config=fake_cfg,
                result=fake_res,
                api_call_log_row=None,
                source_id="src-1",
                target_type="span",
                feedback_id=None,
            )
        assert len(emitted) == 1
        assert emitted[0].amount == 0.05
        assert emitted[0].properties.get("pricing_source") == "unknown"
        assert "raw_cost_usd" not in emitted[0].properties


@pytest.mark.django_db
class TestSdkAndUtilEvalBillingConsistencyAndUnknownCost:
    def test_sdk_run_eval_emits_credits_and_handles_unknown_model_none_cost(self):
        from sdk.utils.evaluations import _run_eval

        org, ws = _make_org_ws("SdkEvalConsistency")
        user = ws.created_by
        tpl = SimpleNamespace(
            id=uuid4(),
            name="custom_unknown_judge",
            config={"model": "custom-unlisted-model", "eval_type_id": "llm_judge"},
            eval_class="llm_as_a_judge",
            template_type="llm",
            is_custom=True,
            is_user_eval_template=True,
            eval_type="llm",
        )
        fake_result = SimpleNamespace(
            data={"input": "hello"},
            failure=False,
            reason="ok",
            runtime=10,
            model_used="custom-unlisted-model",
            metrics={},
            metadata={},
            output_type="boolean",
            value=True,
            cost={"total_cost": None, "pricing_source": "unknown"},
            token_usage={"prompt_tokens": 50, "completion_tokens": 10},
            evaluator=None,
        )
        fake_bcfg = SimpleNamespace(
            get_eval_per_run_fee=lambda: 0.0005,
            calculate_ai_credits=lambda usd: float(usd) * 100.0,
        )
        emitted = []
        with (
            patch(
                "sdk.utils.evaluations._log_and_deduct_cost_for_standalone_eval",
                return_value=None,
            ),
            patch("evaluations.engine.run_eval", return_value=fake_result),
            patch("ee.usage.services.config.BillingConfig.get", return_value=fake_bcfg),
            patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
        ):
            out = _run_eval(
                eval_template=tpl,
                inputs={"input": "hello"},
                model="custom-unlisted-model",
                user=user,
                workspace=ws,
                organization=org,
            )
        assert out is not None
        assert len(emitted) == 1
        assert emitted[0].amount == pytest.approx(0.05)
        assert emitted[0].properties.get("pricing_source") == "unknown"
        assert "raw_cost_usd" not in emitted[0].properties
        assert "count_is_runs" not in emitted[0].properties
        assert "unit" not in emitted[0].properties

    def test_sdk_run_protect_emits_credits_and_handles_unknown_model_none_cost(self):
        from sdk.utils.evaluations import _run_protect

        org, ws = _make_org_ws("SdkProtectConsistency")
        user = ws.created_by
        tpl = SimpleNamespace(
            id=uuid4(),
            eval_id="protect-tox-1",
            name="toxicity",
            config={"required_keys": ["input"]},
            eval_class="protect",
            is_custom=False,
            is_user_eval_template=False,
            eval_type="protect",
        )
        fake_result = SimpleNamespace(
            data={"input": "hi"},
            failure=False,
            reason="safe",
            runtime=5,
            model_used="protect_custom_unlisted",
            metrics={},
            metadata={},
            output_type="boolean",
            value=False,
            cost={"total_cost": None, "pricing_source": "unknown"},
            token_usage={"prompt_tokens": 20, "completion_tokens": 5},
            evaluator=None,
        )
        fake_bcfg = SimpleNamespace(
            get_eval_per_run_fee=lambda: 0.0005,
            calculate_ai_credits=lambda usd: float(usd) * 100.0,
        )
        emitted = []
        with (
            patch(
                "sdk.utils.evaluations.EvalTemplate.no_workspace_objects.get",
                return_value=tpl,
            ),
            patch(
                "sdk.utils.evaluations._log_and_deduct_cost_for_standalone_eval",
                return_value=None,
            ),
            patch("evaluations.engine.run_eval", return_value=fake_result),
            patch(
                "agentic_eval.core_evals.fi_utils.token_count_helper.calculate_total_cost",
                return_value={"total_cost": None, "pricing_source": "unknown"},
            ),
            patch("ee.usage.services.config.BillingConfig.get", return_value=fake_bcfg),
            patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
        ):
            out = _run_protect(
                inputs={"input": "hi"},
                config={},
                protect_flash=False,
                eval_id="protect-tox-1",
                user=user,
                sdk_uuid=str(uuid4()),
                workspace=ws,
            )
        assert out is not None
        assert len(emitted) == 1
        assert emitted[0].amount == pytest.approx(0.05)
        assert emitted[0].properties.get("pricing_source") == "unknown"
        assert "raw_cost_usd" not in emitted[0].properties
        assert "count_is_runs" not in emitted[0].properties
        assert "unit" not in emitted[0].properties


@pytest.mark.django_db
class TestMeteringIntegrityAndEdgeCases:
    def test_platform_provenance_required_for_infra_waiver_and_platform_internal_waived(
        self, monkeypatch
    ):
        """Guest-reported infrastructure domain without platform provenance is billed;
        platform_internal attribution and platform-verified connectivity are waived."""
        from simulate.services.harness_failure_attribution import Attribution

        org, ws = _make_org_ws("ProvenanceWaiver")
        monkeypatch.setattr(harness_usage, "is_cloud_billing_active", lambda: True)
        monkeypatch.setattr(harness_usage, "is_oss", lambda: False)

        job = _make_hosted_job(org, ws)
        t0 = datetime(2026, 12, 12, 10, 0, 0, tzinfo=UTC)
        t1 = t0 + timedelta(seconds=90)

        # 1) Guest terminal_failure without evidence_source="platform" is still billed.
        guest_attempt = HostedHarnessAttempt.no_workspace_objects.create(
            job=job,
            attempt_number=1,
            expires_at=timezone.now() + timedelta(hours=1),
            state=HostedHarnessAttempt.State.FAILED,
            terminal_failure={"domain": "infrastructure", "reason": "guest_error"},
        )
        emitted = []
        with (
            patch.object(
                harness_usage.transaction, "on_commit", side_effect=lambda fn: fn()
            ),
            patch(
                "ee.usage.services.emitter.emit_checked",
                side_effect=lambda ev: (emitted.append(ev), True)[1],
            ),
        ):
            with patch.object(harness_usage.timezone, "now", return_value=t0):
                harness_usage.record_sandbox_runtime(
                    guest_attempt, started=True, vcpus=4, ram_gib=8, ttl_seconds=600
                )
            with patch.object(harness_usage.timezone, "now", return_value=t1):
                harness_usage.record_sandbox_runtime(guest_attempt, final=True)
        guest_attempt.refresh_from_db()
        assert guest_attempt.sandbox_runtime["billable_seconds"] == pytest.approx(90.0)
        assert len(emitted) == 2

        # 2) Real Attribution.PLATFORM_INTERNAL clears unflushed pending intervals cleanly.
        platform_attempt = HostedHarnessAttempt.no_workspace_objects.create(
            job=job,
            attempt_number=2,
            expires_at=timezone.now() + timedelta(hours=1),
            state=HostedHarnessAttempt.State.FAILED,
            failure_attribution=Attribution.PLATFORM_INTERNAL,
        )
        emitted.clear()
        with (
            patch.object(
                harness_usage.transaction, "on_commit", side_effect=lambda fn: fn()
            ),
            patch("ee.usage.services.emitter.emit_checked", return_value=False),
        ):
            with patch.object(harness_usage.timezone, "now", return_value=t0):
                harness_usage.record_sandbox_runtime(
                    platform_attempt, started=True, vcpus=4, ram_gib=8, ttl_seconds=600
                )
            with patch.object(
                harness_usage.timezone, "now", return_value=t0 + timedelta(seconds=30)
            ):
                harness_usage.record_sandbox_runtime(platform_attempt)
        with (
            patch.object(
                harness_usage.transaction, "on_commit", side_effect=lambda fn: fn()
            ),
            patch(
                "ee.usage.services.emitter.emit_checked",
                side_effect=lambda ev: (emitted.append(ev), True)[1],
            ),
        ):
            with patch.object(harness_usage.timezone, "now", return_value=t1):
                harness_usage.record_sandbox_runtime(platform_attempt, final=True)
        platform_attempt.refresh_from_db()
        assert platform_attempt.sandbox_runtime["billable_seconds"] == pytest.approx(
            0.0
        )
        assert platform_attempt.sandbox_runtime["pending_billing_intervals"] == []
        assert emitted == []

        # 3) Platform-verified connectivity failure is waived.
        conn_attempt = HostedHarnessAttempt.no_workspace_objects.create(
            job=job,
            attempt_number=3,
            expires_at=timezone.now() + timedelta(hours=1),
            state=HostedHarnessAttempt.State.FAILED,
            terminal_failure={"domain": "connectivity", "evidence_source": "platform"},
        )
        assert harness_usage._is_platform_infra_failure(conn_attempt) is True

    def test_runner_persists_pending_intervals_and_backend_seal_flushes_outside_atomic(
        self, monkeypatch
    ):
        """Sandbox runner without billing config still persists pending intervals with
        observed_at, and backend seal_hosted_harness_usage flushes them outside atomic()."""
        from simulate.models import HostedHarnessCleanupReceipt
        from simulate.tasks.hosted_harness_usage import seal_hosted_harness_usage

        org, ws = _make_org_ws("RunnerSeal")
        monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
        monkeypatch.setattr(harness_usage, "is_cloud_billing_active", lambda: False)

        job = _make_hosted_job(org, ws)
        attempt = HostedHarnessAttempt.no_workspace_objects.create(
            job=job,
            attempt_number=1,
            expires_at=timezone.now() + timedelta(hours=1),
            state=HostedHarnessAttempt.State.RUNNING,
        )
        t0 = datetime(2026, 11, 30, 23, 55, 0, tzinfo=UTC)
        t1 = t0 + timedelta(seconds=120)
        t_next_month = datetime(2026, 12, 1, 0, 10, 0, tzinfo=UTC)

        # Runner side: is_cloud_billing_active() is False, yet interval is persisted.
        with patch.object(harness_usage.timezone, "now", return_value=t0):
            harness_usage.record_sandbox_runtime(
                attempt, started=True, vcpus=4, ram_gib=8, ttl_seconds=600
            )
        with patch.object(harness_usage.timezone, "now", return_value=t1):
            harness_usage.record_sandbox_runtime(attempt, final=True, ended_at=t1)

        attempt.refresh_from_db()
        pending = attempt.sandbox_runtime.get("pending_billing_intervals") or []
        assert len(pending) == 1
        assert pending[0]["observed_at"] == t1.isoformat()

        HostedHarnessCleanupReceipt.no_workspace_objects.create(
            attempt=attempt,
            verified_absent=True,
            details={},
        )

        # Backend seal side: billing active; emit runs outside transaction.atomic()
        # and stamps the original interval observed_at (preserving November period).
        monkeypatch.setattr(harness_usage, "is_cloud_billing_active", lambda: True)
        emitted = []
        base_atomic_depth = len(transaction.get_connection().atomic_blocks)
        atomic_depths = []

        def _capture_checked(ev):
            atomic_depths.append(len(transaction.get_connection().atomic_blocks))
            emitted.append(ev)
            return True

        with (
            patch(
                "ee.usage.services.emitter.emit_checked", side_effect=_capture_checked
            ),
            patch.object(harness_usage.timezone, "now", return_value=t_next_month),
            patch.object(harness_usage, "finalize_run_cost", return_value=False),
            patch.object(harness_usage, "price_run", return_value=None),
        ):
            res = seal_hosted_harness_usage._original_func(str(attempt.id))

        assert res["sealed"] is True
        assert len(emitted) == 2
        assert atomic_depths == [base_atomic_depth, base_atomic_depth]
        assert emitted[0].timestamp == t1
        attempt.refresh_from_db()
        assert attempt.sandbox_runtime["billed_seconds"] == pytest.approx(120.0)
        assert attempt.sandbox_runtime["pending_billing_intervals"] == []

    def test_harness_consumption_and_serializer_route_rl_model_records_cleanly(self):
        """RL model records validate through HarnessUsageRecordSerializer and accumulate
        in rl_environment_model_usd without crashing or inflating voice_sim_minutes."""
        from simulate.serializers.harness_usage import HarnessUsageRecordSerializer

        now_iso = timezone.now().isoformat()
        rec_ser = HarnessUsageRecordSerializer(
            data={
                "id": str(uuid4()),
                "action": "rl_environment_model_micros",
                "scenario_key": "sc-rl",
                "amount": 1_000_000,
                "occurred_at": now_iso,
                "funding": "platform",
                "outcome": "completed",
                "provider_cost_usd": "0.250000",
            }
        )
        assert rec_ser.is_valid(), rec_ser.errors
        assert rec_ser.validated_data["provider_cost_usd"] == Decimal("0.250000")

        org, ws = _make_org_ws("RlConsumption")
        job = _make_hosted_job(org, ws)
        HostedHarnessAttempt.no_workspace_objects.create(
            job=job,
            attempt_number=1,
            expires_at=timezone.now() + timedelta(hours=1),
            state=HostedHarnessAttempt.State.COMPLETED,
            receipt_history={
                "sc-1": {"status": "passed", "body": {"call": {"id": "c1"}}},
                "sc-2": {"status": "passed", "body": {"call": {"id": "c2"}}},
            },
            usage_report={
                "records": [
                    {
                        "id": str(uuid4()),
                        "scenario_key": "sc-1",
                        "action": "rl_environment_model_usd",
                        "amount": "1.00",
                        "occurred_at": now_iso,
                        "funding": "platform",
                        "outcome": "completed",
                    },
                    {
                        "id": str(uuid4()),
                        "scenario_key": "sc-2",
                        "action": "rl_environment_model_micros",
                        "amount": 500_000,
                        "occurred_at": now_iso,
                        "funding": "platform",
                        "outcome": "completed",
                    },
                ]
            },
        )
        used = harness_usage.harness_consumption(job)
        assert used is not None
        assert used["voice_sim_minutes"] == 0
        assert used["rl_environment_model_usd"] == pytest.approx(1.5)

    def test_contract_observe_retention_traces_only_future_ignored_and_tier_floor_enforced(
        self,
    ):
        """observe_retention_days applies only to traces; future ACTIVE contracts are not
        honored early; get_effective_retention_days enforces the upgraded tier floor."""
        from ee.usage.models.retention_policy import (
            OrganizationRetentionPolicy,
            RetentionDataTypeChoices,
        )

        # 1) Traces-only observe_retention_days=365 on Business stays 90d for gateway_logs
        org_biz, _ws = _make_org_ws("RetentionTracesOnly")
        OrganizationBillingContract.objects.create(
            organization=org_biz,
            plan_key="business",
            status=ContractStatusChoices.ACTIVE,
            contract_start_date=date.today() - timedelta(days=1),
            contract_end_date=date.today() + timedelta(days=365),
            observe_retention_days=365,
            extra_limits={},
        )
        with patch.object(
            retention_svc, "_retention_deletion_worker_available", return_value=True
        ):
            summary = retention_svc.get_org_retention_summary(org_biz)
            by_dt = {row["data_type"]: row for row in summary["data_types"]}
            assert by_dt["traces"]["included_days"] == 365
            assert by_dt["gateway_logs"]["included_days"] == 90
            assert by_dt["eval_results"]["included_days"] == 90

            preview = retention_svc.preview_retention_change(
                org_biz, {"data_type": "gateway_logs", "days": 90}
            )
            assert preview["retention"]["included_days"] == 90

            # Explicit lower row (e.g. 14d from prior Developer tier) is floored to 90d
            OrganizationRetentionPolicy.objects.create(
                organization=org_biz,
                data_type=RetentionDataTypeChoices.GATEWAY_LOGS,
                retention_days=14,
            )
            assert (
                retention_svc.get_effective_retention_days(
                    str(org_biz.pk), "gateway_logs"
                )
                == 90
            )

        # 2) Future ACTIVE contract is not honored before contract_start_date
        org_future, _ws2 = _make_org_ws("RetentionFuture")
        OrganizationBillingContract.objects.create(
            organization=org_future,
            plan_key="enterprise",
            status=ContractStatusChoices.ACTIVE,
            contract_start_date=date.today() + timedelta(days=15),
            contract_end_date=date.today() + timedelta(days=380),
            observe_retention_days=365,
        )
        with patch.object(
            retention_svc, "_retention_deletion_worker_available", return_value=True
        ):
            assert (
                retention_svc.get_effective_retention_days(str(org_future.pk), "traces")
                is None
            )
            cfg = retention_svc.resolve_org_plan_config(org_future)
            assert cfg.plan_key == "developer"

    def test_voice_non_finite_naive_ended_at_and_unknown_model_log_ingestion_and_mcp(
        self, monkeypatch
    ):
        """Covers non-finite voice durations, deterministic voice event IDs, explicit
        naive ended_at handling, unknown-model log_ingestion warning, and MCP status allowlist."""
        from agentic_eval.core_evals.fi_utils.token_count_helper import (
            calculate_total_cost,
        )
        from mcp_server.models import MCPConnection, MCPSession
        from mcp_server.usage_helpers import record_usage

        assert harness_usage.voice_billable_seconds(float("nan")) == 0
        assert harness_usage.voice_billable_seconds(float("inf")) == 0
        assert harness_usage.voice_billable_seconds(float("-inf")) == 0
        cid = uuid4()
        assert harness_usage.voice_call_usage_event_id(
            cid
        ) == harness_usage.voice_call_usage_event_id(cid)

        # Explicit naive ended_at at +500s is normalized to UTC and not clamped to 120s.
        org, ws = _make_org_ws("ObservedEnd")
        monkeypatch.setattr(harness_usage, "is_cloud_billing_active", lambda: True)
        monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
        job = _make_hosted_job(org, ws)
        attempt = HostedHarnessAttempt.no_workspace_objects.create(
            job=job,
            attempt_number=1,
            expires_at=timezone.now() + timedelta(hours=1),
            state=HostedHarnessAttempt.State.RUNNING,
        )
        t0 = datetime(2026, 12, 12, 10, 0, 0, tzinfo=UTC)
        naive_end = datetime(2026, 12, 12, 10, 8, 20)  # +500s naive UTC
        with (
            patch.object(
                harness_usage.transaction, "on_commit", side_effect=lambda fn: fn()
            ),
            patch("ee.usage.services.emitter.emit_checked", return_value=True),
        ):
            with patch.object(harness_usage.timezone, "now", return_value=t0):
                harness_usage.record_sandbox_runtime(
                    attempt, started=True, vcpus=4, ram_gib=8, ttl_seconds=3600
                )
            with patch.object(
                harness_usage.timezone, "now", return_value=t0 + timedelta(seconds=510)
            ):
                harness_usage.record_sandbox_runtime(
                    attempt, final=True, ended_at=naive_end
                )
        attempt.refresh_from_db()
        assert attempt.sandbox_runtime["billable_seconds"] == pytest.approx(500.0)

        # Unknown model with 0 input_characters / 0.0 audio_seconds returns unknown (not TTS)
        res = calculate_total_cost(
            "custom-unlisted-model-v99",
            {
                "prompt_tokens": 100,
                "completion_tokens": 50,
                "input_characters": 0,
                "audio_seconds": 0.0,
            },
        )
        assert res["total_cost"] is None
        assert res["pricing_source"] == "unknown"

        # MCP usage helper skips non-success statuses even when error_msg is empty
        user = ws.created_by
        conn = MCPConnection.objects.create(
            organization=org, workspace=ws, user=user, connection_mode="stdio"
        )
        session = MCPSession.objects.create(
            connection=conn, organization=org, workspace=ws, user=user
        )
        emitted = []
        with (
            patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
            patch("django.db.transaction.on_commit", side_effect=lambda fn: fn()),
        ):
            for non_ok in ("timeout", "cancelled", "rate_limited", "denied"):
                record_usage(session, "search", "observe", {}, non_ok, "", 10)
        assert emitted == []
