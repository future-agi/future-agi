"""Real-DB regression tests for org data retention enforcement across evals,
simulation recordings, gateway request logs, Cloud PlanEntitlement windows,
Celery beat registration, and Cloud enforcement_available reporting."""

from __future__ import annotations

import sys
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from agentcc.models import AgentccRequestLog
from agentcc.services import retention as gw_retention
from ee.usage.models.retention_policy import (
    OrganizationRetentionPolicy,
    RetentionDataTypeChoices,
)
from ee.usage.models.usage import PlanChoices, PlanEntitlement
from ee.usage.services import data_retention_enforcement as dre
from ee.usage.services import retention_policy as rp
from model_hub.models.ai_model import AIModel
from model_hub.models.choices import DatasetSourceChoices, StatusType
from model_hub.models.develop_dataset import Dataset
from simulate.models.agent_definition import AgentDefinition
from simulate.models.scenarios import Scenarios
from simulate.models.simulator_agent import SimulatorAgent
from simulate.models.test_execution import (
    CallExecution,
    CallExecutionSnapshot,
    RunTest,
    TestExecution,
)
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace


def _make_org_context(suffix: str) -> tuple[Organization, Workspace, User]:
    org = Organization.objects.create(name=f"Retention Org {suffix}")
    ws = Workspace.objects.create(name=f"WS {suffix}", organization=org)
    user = User.objects.create(
        email=f"ret-{suffix}-{uuid.uuid4().hex[:6]}@example.test",
        organization=org,
    )
    return org, ws, user


def _make_eval_row(
    org: Organization,
    ws: Workspace,
    *,
    created_at: datetime,
    eval_type: str = "toxicity",
) -> EvalLogger:
    project = Project.objects.create(
        name=f"proj-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=ws,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    trace = Trace.objects.create(project=project)
    span = ObservationSpan.objects.create(
        id=f"sp-{uuid.uuid4().hex}",
        trace=trace,
        project=project,
        name="span",
    )
    row = EvalLogger.no_workspace_objects.create(
        trace=trace,
        observation_span=span,
        eval_type_id=eval_type,
        output_float=0.8,
    )
    EvalLogger.no_workspace_objects.filter(pk=row.pk).update(created_at=created_at)
    row.refresh_from_db()
    return row


def _make_sim_call_and_snapshot(
    org: Organization,
    ws: Workspace,
    user: User,
    *,
    created_at: datetime,
    bucket: str = "fi-uploads",
) -> tuple[CallExecution, CallExecutionSnapshot]:
    agent_def = AgentDefinition.objects.create(
        agent_name=f"Agent {uuid.uuid4().hex[:6]}",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+1234567890",
        inbound=True,
        description="Test agent",
        organization=org,
        workspace=ws,
        languages=["en"],
    )
    sim_agent = SimulatorAgent.objects.create(
        name=f"Sim {uuid.uuid4().hex[:6]}",
        prompt="Caller prompt",
        voice_provider="elevenlabs",
        voice_name="marissa",
        model="gpt-4",
        organization=org,
        workspace=ws,
    )
    dataset = Dataset.no_workspace_objects.create(
        name=f"DS {uuid.uuid4().hex[:6]}",
        organization=org,
        workspace=ws,
        user=user,
        source=DatasetSourceChoices.SCENARIO.value,
    )
    scenario = Scenarios.objects.create(
        name=f"Scenario {uuid.uuid4().hex[:6]}",
        description="Test scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=org,
        workspace=ws,
        dataset=dataset,
        agent_definition=agent_def,
        status=StatusType.COMPLETED.value,
    )
    run_test = RunTest.objects.create(
        name=f"Run {uuid.uuid4().hex[:6]}",
        description="Run test",
        agent_definition=agent_def,
        simulator_agent=sim_agent,
        organization=org,
        workspace=ws,
    )
    run_test.scenarios.add(scenario)
    agent_version = agent_def.create_version(
        description="Test agent v1",
        commit_message="v1",
    )
    execution = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=1,
        simulator_agent=sim_agent,
        agent_definition=agent_def,
        agent_version=agent_version,
        scenario_ids=[str(scenario.id)],
    )
    call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        phone_number="+15551230000",
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
        recording_available=True,
    )
    call_url = f"https://storage.googleapis.com/{bucket}/alk-sim/recordings/{org.id}/{call.id}/combined/audio.wav"
    stereo_url = f"https://storage.googleapis.com/{bucket}/alk-sim/recordings/{org.id}/{call.id}/stereo/audio.wav"
    CallExecution.no_workspace_objects.filter(pk=call.pk).update(
        recording_url=call_url,
        stereo_recording_url=stereo_url,
        recording_available=True,
        created_at=created_at,
    )
    call.refresh_from_db()

    snap = CallExecutionSnapshot.objects.create(
        call_execution=call,
        recording_url=f"https://storage.googleapis.com/{bucket}/alk-sim/recordings/{org.id}/{call.id}/combined/snap.wav",
    )
    CallExecutionSnapshot.no_workspace_objects.filter(pk=snap.pk).update(
        created_at=created_at,
    )
    snap.refresh_from_db()
    return call, snap


@pytest.mark.django_db
def test_purge_expired_eval_results_reads_cloud_plan_entitlement_and_isolates_orgs():
    """Real DB test: PlanEntitlement retention_eval_results_days purges expired org rows
    while preserving unexpired rows and other-org expired rows."""
    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
    org_a, ws_a, _ = _make_org_context("eval-a")
    org_b, ws_b, _ = _make_org_context("eval-b")

    PlanEntitlement.objects.create(
        organization=org_a,
        plan=PlanChoices.PAYG,
        feature="retention_eval_results_days",
        value_int=30,
    )
    # org_b has unlimited (-1) entitlement and must not be purged.
    PlanEntitlement.objects.create(
        organization=org_b,
        plan=PlanChoices.ENTERPRISE,
        feature="retention_eval_results_days",
        value_int=-1,
    )

    expired_a = _make_eval_row(org_a, ws_a, created_at=now - timedelta(days=45))
    fresh_a = _make_eval_row(org_a, ws_a, created_at=now - timedelta(days=5))
    expired_b = _make_eval_row(org_b, ws_b, created_at=now - timedelta(days=45))

    summary = dre.purge_expired_eval_results(now=now)

    assert summary[str(org_a.id)] == {"eval_results": 1}
    assert str(org_b.id) not in summary

    expired_a.refresh_from_db()
    fresh_a.refresh_from_db()
    expired_b.refresh_from_db()
    assert expired_a.deleted is True
    assert fresh_a.deleted is False
    assert expired_b.deleted is False


@pytest.mark.django_db
def test_purge_expired_simulation_recordings_real_db_deletes_files_and_preserves_unexpired_and_other_org():
    """Real DB test: simulation recording purge honors Cloud PlanEntitlement, removes
    backing storage objects, clears URLs + recording_available, and isolates tenants."""
    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
    bucket = "fi-uploads"
    org_a, ws_a, user_a = _make_org_context("rec-a")
    org_b, ws_b, user_b = _make_org_context("rec-b")

    PlanEntitlement.objects.create(
        organization=org_a,
        plan=PlanChoices.PAYG,
        feature="retention_sim_recordings_days",
        value_int=14,
    )

    old_call_a, old_snap_a = _make_sim_call_and_snapshot(
        org_a, ws_a, user_a, created_at=now - timedelta(days=30), bucket=bucket
    )
    fresh_call_a, fresh_snap_a = _make_sim_call_and_snapshot(
        org_a, ws_a, user_a, created_at=now - timedelta(days=2), bucket=bucket
    )
    old_call_b, old_snap_b = _make_sim_call_and_snapshot(
        org_b, ws_b, user_b, created_at=now - timedelta(days=30), bucket=bucket
    )

    storage_client = MagicMock()
    with (
        patch("tfc.settings.settings.UPLOAD_BUCKET_NAME", bucket),
        patch(
            "tfc.utils.storage_client.get_storage_client", return_value=storage_client
        ),
    ):
        summary = dre.purge_expired_simulation_recordings(now=now)

    assert summary[str(org_a.id)] == {"scrubbed_rows": 2, "deleted_objects": 3}
    assert str(org_b.id) not in summary
    assert storage_client.remove_object.call_count == 3

    for obj in (
        old_call_a,
        old_snap_a,
        fresh_call_a,
        fresh_snap_a,
        old_call_b,
        old_snap_b,
    ):
        obj.refresh_from_db()

    assert old_call_a.recording_url == ""
    assert old_call_a.stereo_recording_url == ""
    assert old_call_a.recording_available is False
    assert old_snap_a.recording_url == ""

    assert fresh_call_a.recording_url != ""
    assert fresh_call_a.recording_available is True
    assert fresh_snap_a.recording_url != ""

    assert old_call_b.recording_url != ""
    assert old_call_b.recording_available is True
    assert old_snap_b.recording_url != ""


@pytest.mark.django_db
def test_purge_expired_simulation_recordings_fail_safe_preserves_url_on_storage_error():
    """Fail-safe: a storage failure preserves the recording URL & recording_available=True
    for retry instead of silently orphaning the object or looping forever."""
    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
    bucket = "fi-uploads"
    org, ws, user = _make_org_context("rec-err")

    OrganizationRetentionPolicy.objects.create(
        organization=org,
        data_type=RetentionDataTypeChoices.SIMULATION_RECORDINGS,
        retention_days=7,
    )

    failing_call, _ = _make_sim_call_and_snapshot(
        org, ws, user, created_at=now - timedelta(days=20), bucket=bucket
    )
    ok_call, _ = _make_sim_call_and_snapshot(
        org, ws, user, created_at=now - timedelta(days=20), bucket=bucket
    )
    original_url = failing_call.recording_url

    def flaky_remove(bkt: str, key: str) -> None:
        if str(failing_call.id) in key:
            raise OSError("transient storage 503")

    storage_client = MagicMock()
    storage_client.remove_object.side_effect = flaky_remove

    with (
        patch("tfc.settings.settings.UPLOAD_BUCKET_NAME", bucket),
        patch(
            "tfc.utils.storage_client.get_storage_client", return_value=storage_client
        ),
    ):
        # batch_size=1 exercises keyset pagination when the first row stays unscrubbed.
        summary = dre.purge_expired_simulation_recordings(now=now, batch_size=1)

    assert summary[str(org.id)]["failed_objects"] == 3
    assert summary[str(org.id)]["deleted_objects"] == 3

    failing_call.refresh_from_db()
    ok_call.refresh_from_db()
    assert failing_call.recording_url == original_url
    assert failing_call.recording_available is True
    assert ok_call.recording_url == ""
    assert ok_call.recording_available is False


@pytest.mark.django_db
def test_purge_expired_request_logs_honors_cloud_plan_entitlement_and_isolates_orgs():
    """Gateway request-log purge reads Cloud PlanEntitlement retention_gateway_logs_days."""
    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
    org_a = Organization.objects.create(name="GW Ret A")
    org_b = Organization.objects.create(name="GW Ret B")

    PlanEntitlement.objects.create(
        organization=org_a,
        plan=PlanChoices.PAYG,
        feature="retention_gateway_logs_days",
        value_int=30,
    )

    old_a = AgentccRequestLog.objects.create(
        organization=org_a,
        request_id=f"req-old-a-{uuid.uuid4().hex[:8]}",
        provider="openai",
        model="gpt-4o",
        status_code=200,
    )
    fresh_a = AgentccRequestLog.objects.create(
        organization=org_a,
        request_id=f"req-fresh-a-{uuid.uuid4().hex[:8]}",
        provider="openai",
        model="gpt-4o",
        status_code=200,
    )
    old_b = AgentccRequestLog.objects.create(
        organization=org_b,
        request_id=f"req-old-b-{uuid.uuid4().hex[:8]}",
        provider="openai",
        model="gpt-4o",
        status_code=200,
    )
    AgentccRequestLog.objects.filter(pk=old_a.pk).update(
        created_at=now - timedelta(days=45)
    )
    AgentccRequestLog.objects.filter(pk=fresh_a.pk).update(
        created_at=now - timedelta(days=5)
    )
    AgentccRequestLog.objects.filter(pk=old_b.pk).update(
        created_at=now - timedelta(days=45)
    )

    res = gw_retention.purge_expired_request_logs(now=now)
    assert res[str(org_a.id)] == {"request_logs": 1}
    assert str(org_b.id) not in res
    assert not AgentccRequestLog.objects.filter(pk=old_a.pk).exists()
    assert AgentccRequestLog.objects.filter(pk=fresh_a.pk).exists()
    assert AgentccRequestLog.objects.filter(pk=old_b.pk).exists()


def test_agentcc_retention_celery_beat_registered_and_oss_safe():
    """Celery beat registers agentcc.purge_expired_request_logs and runs without ee."""
    from agentcc.tasks import purge_expired_request_logs_task
    from tfc.celery import celery_app

    entry = celery_app.conf.beat_schedule.get("agentcc_purge_expired_request_logs")
    assert entry is not None
    assert entry["task"] == "agentcc.purge_expired_request_logs"
    assert entry["schedule"] == 86400

    with (
        patch.dict(sys.modules, {"ee": None, "ee.usage": None}),
        patch(
            "agentcc.services.retention.purge_expired_request_logs",
            return_value={"org-1": {"request_logs": 2}},
        ) as mock_purge,
    ):
        assert purge_expired_request_logs_task() == {"org-1": {"request_logs": 2}}
        mock_purge.assert_called_once()


@pytest.mark.django_db
def test_cloud_enforcement_available_reflects_actual_worker_not_hardcoded_true():
    """On Cloud (self_hosted=False), enforcement_available must reflect actual worker
    availability instead of hardcoding True."""
    org = Organization.objects.create(name="Cloud Enf Check")

    with (
        patch.object(
            rp,
            "resolve_org_plan_config",
            return_value=rp.PLAN_RETENTION_CONFIGS["team"],
        ),
        patch.object(rp, "_retention_deletion_worker_available", return_value=False),
        patch.object(
            rp,
            "_get_measured_stored_gb_30d",
            return_value={
                RetentionDataTypeChoices.TRACES: rp.Decimal("0"),
                RetentionDataTypeChoices.GATEWAY_LOGS: rp.Decimal("0"),
                RetentionDataTypeChoices.EVAL_RESULTS: rp.Decimal("0"),
                RetentionDataTypeChoices.SIMULATION_RECORDINGS: rp.Decimal("0"),
            },
        ),
    ):
        summary_off = rp.get_org_retention_summary(
            org, is_admin=True, self_hosted=False
        )
        preview_off = rp.preview_retention_change(
            org, {"data_type": "traces", "days": 90}, self_hosted=False
        )
        assert summary_off["enforcement_available"] is False
        assert preview_off["enforcement_available"] is False
        assert summary_off["policies"]["traces"]["read_only"] is True

    with (
        patch.object(
            rp,
            "resolve_org_plan_config",
            return_value=rp.PLAN_RETENTION_CONFIGS["team"],
        ),
        patch.object(rp, "_retention_deletion_worker_available", return_value=True),
        patch.object(
            rp,
            "_get_measured_stored_gb_30d",
            return_value={
                RetentionDataTypeChoices.TRACES: rp.Decimal("0"),
                RetentionDataTypeChoices.GATEWAY_LOGS: rp.Decimal("0"),
                RetentionDataTypeChoices.EVAL_RESULTS: rp.Decimal("0"),
                RetentionDataTypeChoices.SIMULATION_RECORDINGS: rp.Decimal("0"),
            },
        ),
    ):
        summary_on = rp.get_org_retention_summary(org, is_admin=True, self_hosted=False)
        preview_on = rp.preview_retention_change(
            org, {"data_type": "traces", "days": 90}, self_hosted=False
        )
        assert summary_on["enforcement_available"] is True
        assert preview_on["enforcement_available"] is True
