"""Real-DB regression tests for org data retention enforcement across evals,
simulation recordings, gateway request logs, Cloud PlanEntitlement windows,
Celery beat registration, and Cloud enforcement_available reporting."""

from __future__ import annotations

import sys
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import ModuleType
from unittest.mock import MagicMock, patch

import pytest
from django.db import DatabaseError
from django.test import override_settings
from django.utils import timezone

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from agentcc.models import AgentccOrgConfig, AgentccRequestLog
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


@pytest.fixture(autouse=True)
def _deletion_is_turned_on(settings):
    """These tests are about what goes then. Off: test_retention_counts_before_it_deletes."""
    settings.RETENTION_DELETES_DATA = True


@pytest.fixture(autouse=True)
def _saved_windows_are_enforced():
    """As on Cloud: a build without ``ee.cloud`` deletes by no saved window."""
    with (
        patch.object(rp, "saved_retention_is_enforced", return_value=True),
        patch.object(dre, "saved_retention_is_enforced", return_value=True),
    ):
        yield


@contextmanager
def _plan_windows_setting_on(*, cloud: bool = True):
    """RETENTION_ENFORCE_PLAN_WINDOWS on, on the given kind of deployment."""
    with (
        override_settings(RETENTION_ENFORCE_PLAN_WINDOWS=True),
        patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=cloud),
    ):
        yield


@contextmanager
def _storage(bucket: str = "fi-uploads"):
    """A stand-in for our bucket; yields the client that would delete from it."""
    client = MagicMock()
    with (
        patch("tfc.settings.settings.UPLOAD_BUCKET_NAME", bucket),
        patch("tfc.utils.storage_client.get_storage_client", return_value=client),
    ):
        yield client


def _make_request_log(org: Organization, *, created_at: datetime) -> AgentccRequestLog:
    log = AgentccRequestLog.objects.create(
        organization=org,
        request_id=f"req-{uuid.uuid4().hex[:12]}",
        provider="openai",
        model="gpt-4o",
        status_code=200,
    )
    AgentccRequestLog.objects.filter(pk=log.pk).update(created_at=created_at)
    return log


def _stored_log(log: AgentccRequestLog) -> AgentccRequestLog:
    """The row as stored, marked deleted or not. Raises if it was removed."""
    return AgentccRequestLog._base_manager.get(pk=log.pk)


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
    """Real DB test: with plan windows on, PlanEntitlement retention_eval_results_days
    purges expired org rows while preserving unexpired and other-org expired rows."""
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

    with _plan_windows_setting_on():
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
    """Real DB test: simulation recording purge honors the window the org chose, removes
    backing storage objects, clears URLs + recording_available, and isolates tenants."""
    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
    bucket = "fi-uploads"
    org_a, ws_a, user_a = _make_org_context("rec-a")
    org_b, ws_b, user_b = _make_org_context("rec-b")

    OrganizationRetentionPolicy.objects.create(
        organization=org_a,
        data_type=RetentionDataTypeChoices.SIMULATION_RECORDINGS,
        retention_days=14,
        days_saved_at=now,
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
        days_saved_at=now,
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
    """With plan windows on, the gateway request-log purge reads the Cloud
    PlanEntitlement retention_gateway_logs_days, and removes expired rows after spend rollup."""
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

    with _plan_windows_setting_on():
        res = gw_retention.purge_expired_request_logs(now=now)
    assert res[str(org_a.id)] == {"request_logs": 1}
    assert str(org_b.id) not in res
    assert not AgentccRequestLog.objects.filter(pk=old_a.pk).exists()
    assert not AgentccRequestLog._base_manager.filter(pk=old_a.pk).exists()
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


def _grandfathered_row(org: Organization, feature: str, days: int) -> None:
    PlanEntitlement.objects.create(
        organization=org,
        plan="grandfathered",
        feature=feature,
        value_int=days,
    )


@pytest.fixture
def cloud():
    """Only Cloud counts the rows of migration 0044."""
    is_installed = rp.apps.is_installed
    with patch.object(
        rp.apps,
        "is_installed",
        side_effect=lambda name: name == "ee.cloud.control_plane" or is_installed(name),
    ):
        yield


def _business_plan():
    return patch.object(
        rp,
        "resolve_org_plan_config",
        return_value=rp.PLAN_RETENTION_CONFIGS["business"],
    )


def _purge_eval_and_gateway_logs(
    org: Organization, ws: Workspace, *, now: datetime, age_days: int
) -> tuple[bool, bool]:
    """Run both purges with plan windows on; did the aged eval row and log survive?"""
    eval_row = _make_eval_row(org, ws, created_at=now - timedelta(days=age_days))
    log = AgentccRequestLog.objects.create(
        organization=org,
        request_id=f"req-aged-{uuid.uuid4().hex[:8]}",
        provider="openai",
        model="gpt-4o",
        status_code=200,
    )
    AgentccRequestLog.objects.filter(pk=log.pk).update(
        created_at=now - timedelta(days=age_days)
    )
    with _business_plan(), _plan_windows_setting_on():
        dre.purge_expired_eval_results(now=now)
        gw_retention.purge_expired_request_logs(now=now)
    eval_row.refresh_from_db()
    return eval_row.deleted is False, AgentccRequestLog.objects.filter(
        pk=log.pk
    ).exists()


@pytest.mark.django_db
def test_grandfathered_row_shorter_than_included_days_does_not_cap_upgraded_org():
    """A 30-day grandfathered row on a Business org (90 included days) is a floor,
    not a cap: a saved 180-day window keeps 60-day-old eval results and request logs."""
    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
    org, ws, _ = _make_org_context("gf-short")
    _grandfathered_row(org, "retention_eval_results_days", 30)
    _grandfathered_row(org, "retention_gateway_logs_days", 30)
    OrganizationRetentionPolicy.objects.create(
        organization=org,
        data_type=RetentionDataTypeChoices.EVAL_RESULTS,
        retention_days=180,
    )

    eval_kept, log_kept = _purge_eval_and_gateway_logs(org, ws, now=now, age_days=60)

    assert eval_kept is True
    assert log_kept is True
    with _business_plan(), _plan_windows_setting_on():
        assert dre.plan_entitlement_retention_days_by_org("eval_results") == {}
        assert dre.plan_entitlement_retention_days_by_org("gateway_logs") == {}


@pytest.mark.django_db
def test_explicit_unlimited_override_beats_grandfathered_row_for_both_streams():
    """An explicit ``-1`` override means no cap even when a 30-day grandfathered
    row exists for the same org."""
    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
    org, ws, _ = _make_org_context("explicit-unlimited")
    for feature in ("retention_eval_results_days", "retention_gateway_logs_days"):
        _grandfathered_row(org, feature, 30)
        PlanEntitlement.objects.create(
            organization=org,
            plan=PlanChoices.ENTERPRISE,
            feature=feature,
            value_int=-1,
        )

    eval_kept, log_kept = _purge_eval_and_gateway_logs(org, ws, now=now, age_days=60)

    assert eval_kept is True
    assert log_kept is True
    with _plan_windows_setting_on():
        assert dre.plan_entitlement_retention_days_by_org("gateway_logs") == {}


@pytest.mark.django_db
def test_explicit_longer_override_beats_grandfathered_row_for_both_streams():
    """An explicit 180-day override wins over a 30-day grandfathered row: 60-day-old
    data is kept and the window reported for the org is 180 days."""
    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
    org, ws, _ = _make_org_context("explicit-180")
    for feature in ("retention_eval_results_days", "retention_gateway_logs_days"):
        _grandfathered_row(org, feature, 30)
        PlanEntitlement.objects.create(
            organization=org,
            plan=PlanChoices.ENTERPRISE,
            feature=feature,
            value_int=180,
        )

    eval_kept, log_kept = _purge_eval_and_gateway_logs(org, ws, now=now, age_days=60)

    assert eval_kept is True
    assert log_kept is True
    with _plan_windows_setting_on():
        assert dre.plan_entitlement_retention_days_by_org("eval_results") == {
            str(org.id): 180
        }
        assert gw_retention.resolve_org_gateway_log_retention_days(str(org.id)) == 180
    # Off, the direct resolver gives no plan window either.
    assert gw_retention.resolve_org_gateway_log_retention_days(str(org.id)) is None


@pytest.mark.django_db
def test_grandfathered_row_longer_than_included_days_is_the_window(cloud):
    """A grandfathered 365-day row on a Business org (90 included days) is the
    window: 200-day-old data is kept, 400-day-old data is purged."""
    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
    org, ws, _ = _make_org_context("gf-long")
    _grandfathered_row(org, "retention_eval_results_days", 365)

    with _business_plan(), _plan_windows_setting_on():
        assert dre.plan_entitlement_retention_days_by_org("eval_results") == {
            str(org.id): 365
        }

    kept, _ = _purge_eval_and_gateway_logs(org, ws, now=now, age_days=200)
    purged, _ = _purge_eval_and_gateway_logs(org, ws, now=now, age_days=400)

    assert kept is True
    assert purged is False


@pytest.mark.django_db
def test_contract_lookup_error_aborts_retention_purge_without_deleting_data():
    """A failing contract lookup must fail closed rather than letting a
    migration-0044 grandfathered 30-day row (or shorter explicit row) delete
    data inside an Enterprise-contract org's entitlement window."""
    from ee.usage.models.custom_billing import (
        ContractStatusChoices,
        OrganizationBillingContract,
    )

    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
    org, ws, _ = _make_org_context("contract-err")
    OrganizationBillingContract.objects.create(
        organization=org,
        plan_key="enterprise",
        status=ContractStatusChoices.ACTIVE,
        contract_start_date=now.date() - timedelta(days=30),
    )
    _grandfathered_row(org, "retention_eval_results_days", 30)
    _grandfathered_row(org, "retention_gateway_logs_days", 30)

    eval_row = _make_eval_row(org, ws, created_at=now - timedelta(days=60))
    log = AgentccRequestLog.objects.create(
        organization=org,
        request_id=f"req-contract-err-{uuid.uuid4().hex[:8]}",
        provider="openai",
        model="gpt-4o",
        status_code=200,
    )
    AgentccRequestLog.objects.filter(pk=log.pk).update(
        created_at=now - timedelta(days=60)
    )

    # Control: without a fault, Enterprise contract org keeps 60-day-old data.
    with _plan_windows_setting_on():
        for stream in ("eval_results", "gateway_logs"):
            assert rp.resolve_entitlement_retention_days(str(org.id), stream) is None

    with (
        _plan_windows_setting_on(),
        patch.object(
            OrganizationBillingContract.objects,
            "filter",
            side_effect=DatabaseError("contract lookup unavailable"),
        ),
    ):
        with pytest.raises(DatabaseError, match="contract lookup unavailable"):
            rp.resolve_entitlement_retention_days(str(org.id), "eval_results")
        with pytest.raises(DatabaseError, match="contract lookup unavailable"):
            rp.resolve_entitlement_retention_days(str(org.id), "gateway_logs")
        with pytest.raises(dre.RetentionLookupError):
            dre.purge_expired_eval_results(now=now)
        with pytest.raises(gw_retention.RetentionPurgeError):
            gw_retention.purge_expired_request_logs(now=now)

    eval_row.refresh_from_db()
    assert eval_row.deleted is False
    assert AgentccRequestLog.objects.filter(pk=log.pk).exists()

    # Sibling case: active contract + shorter explicit override row still fails closed
    # when the contract lookup raises.
    PlanEntitlement.objects.create(
        organization=org,
        plan=PlanChoices.ENTERPRISE,
        feature="retention_eval_results_days",
        value_int=30,
    )
    with (
        _plan_windows_setting_on(),
        patch.object(
            OrganizationBillingContract.objects,
            "filter",
            side_effect=DatabaseError("contract lookup unavailable"),
        ),
    ):
        with pytest.raises(DatabaseError, match="contract lookup unavailable"):
            rp.resolve_entitlement_retention_days(str(org.id), "eval_results")


@pytest.mark.django_db
def test_plan_lookup_error_aborts_retention_purge_without_deleting_data(cloud):
    """A failing subscription or Cloud V2 plan lookup must fail closed during
    retention enforcement rather than falling back to developer (14d) and turning
    a grandfathered 30-day row into a deletion window."""
    from ee.usage.models.usage import OrganizationSubscription

    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
    org, ws, _ = _make_org_context("plan-err")
    _grandfathered_row(org, "retention_eval_results_days", 30)
    _grandfathered_row(org, "retention_gateway_logs_days", 30)

    eval_row = _make_eval_row(org, ws, created_at=now - timedelta(days=60))
    log = AgentccRequestLog.objects.create(
        organization=org,
        request_id=f"req-plan-err-{uuid.uuid4().hex[:8]}",
        provider="openai",
        model="gpt-4o",
        status_code=200,
    )
    AgentccRequestLog.objects.filter(pk=log.pk).update(
        created_at=now - timedelta(days=60)
    )

    with (
        _plan_windows_setting_on(),
        patch.object(
            OrganizationSubscription.objects,
            "filter",
            side_effect=DatabaseError("subscription lookup unavailable"),
        ),
    ):
        # Non-strict callers keep their soft developer fallback.
        assert rp.resolve_org_plan_config(org).plan_key == "developer"

        with pytest.raises(DatabaseError, match="subscription lookup unavailable"):
            rp.resolve_entitlement_retention_days(str(org.id), "eval_results")
        with pytest.raises(DatabaseError, match="subscription lookup unavailable"):
            rp.resolve_entitlement_retention_days(str(org.id), "gateway_logs")
        with pytest.raises(dre.RetentionLookupError):
            dre.purge_expired_eval_results(now=now)
        with pytest.raises(gw_retention.RetentionPurgeError):
            gw_retention.purge_expired_request_logs(now=now)

    eval_row.refresh_from_db()
    assert eval_row.deleted is False
    assert AgentccRequestLog.objects.filter(pk=log.pk).exists()

    # Sibling case: Cloud V2 state lookup error also fails closed in strict mode
    # while non-strict resolve_org_plan_config falls back gracefully.
    fake_v2 = ModuleType("ee.cloud.billing.billing_v2_views")

    def _boom(_org):
        raise DatabaseError("cloud v2 state lookup unavailable")

    fake_v2._subscription = _boom  # type: ignore[attr-defined]
    fake_v2.catalog = lambda: {}  # type: ignore[attr-defined]
    fake_v2.state_for = lambda *_args, **_kwargs: {}  # type: ignore[attr-defined]
    fake_cloud = ModuleType("ee.cloud")
    fake_billing = ModuleType("ee.cloud.billing")
    with (
        _plan_windows_setting_on(),
        patch.dict(
            sys.modules,
            {
                "ee.cloud": fake_cloud,
                "ee.cloud.billing": fake_billing,
                "ee.cloud.billing.billing_v2_views": fake_v2,
            },
        ),
    ):
        assert rp.resolve_org_plan_config(org).plan_key == "developer"
        with pytest.raises(DatabaseError, match="cloud v2 state lookup unavailable"):
            rp.resolve_entitlement_retention_days(str(org.id), "eval_results")


NOW = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)


def _aged_data(org: Organization, ws: Workspace, user: User, *, age_days: int):
    """An eval result, a recorded call with a snapshot, and a request log, aged."""
    created_at = NOW - timedelta(days=age_days)
    call, snapshot = _make_sim_call_and_snapshot(org, ws, user, created_at=created_at)
    return (
        _make_eval_row(org, ws, created_at=created_at),
        call,
        snapshot,
        _make_request_log(org, created_at=created_at),
    )


def _run_every_job():
    """Both daily jobs, as the schedules call them."""
    return {
        **dre.enforce_org_data_retention(now=NOW),
        "gateway_logs": gw_retention.purge_expired_request_logs(now=NOW),
    }


def _assert_recording_untouched(call, snapshot):
    links = (call.recording_url, call.stereo_recording_url, snapshot.recording_url)
    call.refresh_from_db()
    snapshot.refresh_from_db()
    assert links == (
        call.recording_url,
        call.stereo_recording_url,
        snapshot.recording_url,
    )
    assert all(links)
    assert call.recording_available is True


@pytest.mark.django_db
@pytest.mark.parametrize(
    "setting, cloud",
    [(False, True), (False, False), (True, False)],
    ids=["cloud-default", "self-hosted-default", "self-hosted-setting-on"],
)
def test_grandfathered_window_alone_expires_nothing(setting, cloud):
    """The 30-day rows every free org got at upgrade are not a choice: 60-day-old
    eval results, recordings and request logs stay, and storage is never asked to
    delete, on Cloud by default and on a self-hosted install whatever the setting."""
    org, ws, user = _make_org_context("gf-only")
    AgentccOrgConfig.no_workspace_objects.create(
        organization=org, version=1, is_active=True, privacy={}
    )
    for stream in ("eval_results", "sim_recordings", "gateway_logs"):
        _grandfathered_row(org, f"retention_{stream}_days", 30)
    eval_row, call, snapshot, log = _aged_data(org, ws, user, age_days=60)

    with (
        _storage() as storage,
        _plan_windows_setting_on(cloud=cloud),
        override_settings(RETENTION_ENFORCE_PLAN_WINDOWS=setting),
    ):
        result = _run_every_job()

    assert all(str(org.id) not in counts for counts in result.values())
    storage.remove_object.assert_not_called()
    eval_row.refresh_from_db()
    assert eval_row.deleted is False
    assert _stored_log(log).deleted is False
    _assert_recording_untouched(call, snapshot)


def test_plan_windows_are_off_unless_configured():
    from django.conf import settings

    assert settings.RETENTION_ENFORCE_PLAN_WINDOWS is False
    with patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True):
        assert rp.plan_windows_enforced() is False
    with _plan_windows_setting_on():
        assert rp.plan_windows_enforced() is True
    with _plan_windows_setting_on(cloud=False):
        assert rp.plan_windows_enforced() is False


@pytest.mark.django_db
def test_plan_windows_on_cloud_mark_rows_but_never_delete_recordings(cloud):
    """With the setting on, Cloud applies the grandfathered 30 days to eval results
    and request logs. Audio is deleted only for a window the org chose."""
    org, ws, user = _make_org_context("gf-cloud-on")
    for stream in ("eval_results", "sim_recordings", "gateway_logs"):
        _grandfathered_row(org, f"retention_{stream}_days", 30)
    eval_row, call, snapshot, log = _aged_data(org, ws, user, age_days=60)

    with _storage() as storage, _plan_windows_setting_on():
        result = _run_every_job()

    assert result["eval_results"][str(org.id)] == {"eval_results": 1}
    assert result["gateway_logs"][str(org.id)] == {"request_logs": 1}
    assert str(org.id) not in result["simulation_recordings"]
    storage.remove_object.assert_not_called()
    eval_row.refresh_from_db()
    assert eval_row.deleted is True
    assert not AgentccRequestLog._base_manager.filter(pk=log.pk).exists()
    _assert_recording_untouched(call, snapshot)


def _choose_window(org: Organization, days: int) -> None:
    for data_type in (
        RetentionDataTypeChoices.EVAL_RESULTS,
        RetentionDataTypeChoices.SIMULATION_RECORDINGS,
        RetentionDataTypeChoices.GATEWAY_LOGS,
    ):
        OrganizationRetentionPolicy.objects.create(
            organization=org,
            data_type=data_type,
            retention_days=days,
            days_saved_at=NOW,
        )


@pytest.mark.django_db
def test_chosen_window_expires_data_and_a_second_run_changes_nothing():
    """A saved policy works with the plan setting off: rows are marked and kept,
    audio is deleted, and running the jobs again finds nothing to do."""
    org, ws, user = _make_org_context("chosen-30")
    _choose_window(org, 30)
    OrganizationRetentionPolicy.objects.filter(
        organization=org, data_type=RetentionDataTypeChoices.GATEWAY_LOGS
    ).update(pending_days=30, pending_effective_at=NOW - timedelta(minutes=1))
    eval_row, call, snapshot, log = _aged_data(org, ws, user, age_days=60)
    fresh = _aged_data(org, ws, user, age_days=5)

    with (
        _storage() as storage,
        patch.object(gw_retention, "runs_cloud", return_value=False),
    ):
        first = _run_every_job()
        second = _run_every_job()

    org_id = str(org.id)
    assert first["eval_results"][org_id] == {"eval_results": 1}
    assert first["gateway_logs"][org_id] == {"request_logs": 1}
    assert first["simulation_recordings"][org_id] == {
        "scrubbed_rows": 2,
        "deleted_objects": 3,
    }
    assert second["eval_results"][org_id] == {"eval_results": 0}
    assert second["gateway_logs"][org_id] == {"request_logs": 0}
    assert second["simulation_recordings"][org_id] == {
        "scrubbed_rows": 0,
        "deleted_objects": 0,
    }
    assert storage.remove_object.call_count == 3

    eval_row.refresh_from_db()
    assert eval_row.deleted is True
    assert not AgentccRequestLog._base_manager.filter(pk=log.pk).exists()
    call.refresh_from_db()
    snapshot.refresh_from_db()
    assert (call.recording_url, snapshot.recording_url) == ("", "")

    fresh_eval, fresh_call, fresh_snapshot, fresh_log = fresh
    fresh_eval.refresh_from_db()
    assert fresh_eval.deleted is False
    assert _stored_log(fresh_log).deleted is False
    _assert_recording_untouched(fresh_call, fresh_snapshot)


@pytest.mark.django_db
def test_developer_plan_does_not_shorten_a_chosen_90_day_window():
    """An install without a plan resolves to Developer (14 days). A saved 90 stays
    90 for the deleting jobs: 60-day-old data is kept."""
    org, ws, user = _make_org_context("chosen-90")
    _choose_window(org, 90)
    eval_row, call, snapshot, log = _aged_data(org, ws, user, age_days=60)

    # The plan clamp only answers where the retention worker is installed.
    with (
        _storage() as storage,
        patch.object(rp, "_retention_deletion_worker_available", return_value=True),
    ):
        assert rp.get_effective_retention_days(str(org.id), "eval_results") == 14
        for data_type in ("eval_results", "simulation_recordings"):
            assert dre.active_retention_days_by_org(data_type, now=NOW) == {
                str(org.id): 90
            }
        _run_every_job()

    storage.remove_object.assert_not_called()
    eval_row.refresh_from_db()
    assert eval_row.deleted is False
    assert _stored_log(log).deleted is False
    _assert_recording_untouched(call, snapshot)


@pytest.mark.django_db
def test_contract_window_alone_does_not_expire_request_logs():
    """A window written in a billing contract is the plan's, not a choice."""
    from ee.usage.models.custom_billing import (
        ContractStatusChoices,
        OrganizationBillingContract,
    )

    org = Organization.objects.create(name="Contract window org")
    AgentccOrgConfig.no_workspace_objects.create(
        organization=org, version=1, is_active=True, privacy={}
    )
    OrganizationBillingContract.objects.create(
        organization=org,
        plan_key="enterprise",
        status=ContractStatusChoices.ACTIVE,
        contract_start_date=NOW.date() - timedelta(days=30),
        extra_limits={"retention_days": {"gateway_logs": 30}},
    )
    log = _make_request_log(org, created_at=NOW - timedelta(days=60))

    with patch.object(rp, "_retention_deletion_worker_available", return_value=True):
        assert rp.get_effective_retention_days(str(org.id), "gateway_logs") == 30
        assert gw_retention.purge_expired_request_logs(now=NOW) == {}
        assert gw_retention.purge_expired_request_records(now=NOW) == {}

    assert _stored_log(log).deleted is False


@pytest.mark.django_db
def test_changing_only_the_log_storage_mode_chooses_no_window():
    """The row saved for a storage mode carries no window, so nothing expires. The
    page still shows the plan's included days."""
    org = Organization.objects.create(name="Storage mode only org")
    log = _make_request_log(org, created_at=NOW - timedelta(days=60))

    with patch("agentcc.services.config_push.push_active_org_config"):
        summary = rp.apply_retention_change(
            org,
            {"gateway_log_storage_mode": "raw_050"},
            stored_gb_map={},
            now=NOW,
            self_hosted=True,
        )
    assert summary["retention_days"]["gateway_logs"] == 14

    assert gw_retention.purge_expired_request_logs(now=NOW) == {}
    assert _stored_log(log).deleted is False


@pytest.mark.django_db
def test_first_chosen_window_waits_out_its_grace():
    """Shortening from the plan's 30 days to 14 expires nothing until the 7-day
    grace ends: the 30 days it starts from were never chosen."""
    org, ws, _ = _make_org_context("first-window")
    _grandfathered_row(org, "retention_eval_results_days", 30)
    eval_row = _make_eval_row(org, ws, created_at=NOW - timedelta(days=60))

    with patch.object(rp, "_retention_deletion_worker_available", return_value=True):
        summary = rp.apply_retention_change(
            org,
            {"data_type": "eval_results", "days": 14, "confirm_shortening": True},
            stored_gb_map={},
            now=NOW,
        )
        assert summary["retention_days"]["eval_results"] == 30
        assert summary["policies"]["eval_results"]["pending_change"]["days"] == 14

        in_grace = dre.purge_expired_eval_results(now=NOW + timedelta(days=6))
        eval_row.refresh_from_db()
        assert in_grace == {}
        assert eval_row.deleted is False

        after_grace = dre.purge_expired_eval_results(now=NOW + timedelta(days=8))

    assert after_grace == {str(org.id): {"eval_results": 1}}
    eval_row.refresh_from_db()
    assert eval_row.deleted is True


@pytest.mark.django_db
def test_downgrade_clears_days_saved_at_so_clamped_window_never_deletes_recordings(
    monkeypatch,
):
    """On Cloud, when a downgrade clamps a row above the new plan ceiling,
    days_saved_at is cleared so the clamped plan window is never treated as
    customer-chosen for recording deletion."""
    monkeypatch.setattr(rp, "runs_cloud", lambda: True)
    monkeypatch.setattr(dre, "_runs_cloud", lambda: True)
    org = Organization.objects.create(name="Downgraded org")
    row = OrganizationRetentionPolicy.objects.create(
        organization=org,
        data_type=RetentionDataTypeChoices.SIMULATION_RECORDINGS,
        retention_days=365,
        gateway_log_storage_mode="off",
        days_saved_at=NOW,
    )

    assert rp.clamp_org_retention_policies_to_plan(org, target_plan="developer") == 1
    with _plan_windows_setting_on():
        assert (
            rp.clamp_org_retention_policies_to_plan(org, target_plan="developer") == 0
        )
        assert (
            dre.active_retention_days_by_org(
                "simulation_recordings", now=NOW, chosen_only=True
            )
            == {}
        )
    row.refresh_from_db()
    assert row.retention_days == 14
    assert row.days_saved_at is None


@pytest.mark.django_db
def test_caller_that_selects_by_a_plan_window_deletes_no_unchosen_recording():
    """The daily job of ee.cloud selects recordings by the plan's window and hands
    them over without a cutoff. Only a window the org chose may delete audio."""
    org, ws, user = _make_org_context("plan-caller")
    _grandfathered_row(org, "retention_sim_recordings_days", 30)
    call, snapshot = _make_sim_call_and_snapshot(
        org, ws, user, created_at=timezone.now() - timedelta(days=60)
    )
    nothing = {"scrubbed_rows": 0, "deleted_objects": 0}

    def scrub():
        return rp.scrub_expired_recording_urls(
            [call, snapshot],
            delete_object_fn=dre.delete_managed_recording_object,
            org_id=str(org.id),
        )

    with _storage() as storage, _plan_windows_setting_on():
        assert scrub() == nothing
        row = OrganizationRetentionPolicy.objects.create(
            organization=org,
            data_type=RetentionDataTypeChoices.SIMULATION_RECORDINGS,
            retention_days=90,
            days_saved_at=timezone.now(),
        )
        assert scrub() == nothing
        storage.remove_object.assert_not_called()
        _assert_recording_untouched(call, snapshot)

        row.retention_days = 45
        row.save()
        assert scrub() == {"scrubbed_rows": 2, "deleted_objects": 3}
    assert storage.remove_object.call_count == 3


@pytest.mark.django_db
def test_recording_of_a_rerun_is_as_old_as_the_rerun():
    """A rerun fills the same call row, so an old ``created_at`` can carry new
    audio. It stays until the new audio is past the chosen window."""
    org, ws, user = _make_org_context("rerun")
    _choose_window(org, 30)
    call, snapshot = _make_sim_call_and_snapshot(
        org, ws, user, created_at=NOW - timedelta(days=40)
    )
    CallExecution.no_workspace_objects.filter(pk=call.pk).update(
        started_at=NOW - timedelta(days=1), completed_at=NOW - timedelta(days=1)
    )
    links = (call.recording_url, call.stereo_recording_url)
    org_id = str(org.id)

    with _storage() as storage:
        first = dre.purge_expired_simulation_recordings(now=NOW)
        call.refresh_from_db()
        assert (call.recording_url, call.stereo_recording_url) == links
        assert call.recording_available is True

        later = dre.purge_expired_simulation_recordings(now=NOW + timedelta(days=30))

    # First the earlier attempt's audio, kept on the snapshot; then the rerun's.
    assert first == {org_id: {"scrubbed_rows": 1, "deleted_objects": 1}}
    assert later == {org_id: {"scrubbed_rows": 1, "deleted_objects": 2}}
    assert storage.remove_object.call_count == 3


@pytest.mark.django_db
def test_developer_days_saved_with_a_log_storage_mode_expire_nothing():
    """A change of the log storage mode used to save the Developer plan's 14 days on
    the row. Nobody chose them, so logs stay. A confirmed choice of 14 works."""
    org = Organization.objects.create(name="Storage mode row org")
    log = _make_request_log(org, created_at=NOW - timedelta(days=60))
    OrganizationRetentionPolicy.objects.create(
        organization=org,
        data_type=RetentionDataTypeChoices.GATEWAY_LOGS,
        retention_days=14,
        gateway_log_storage_mode="raw_050",
    )

    assert gw_retention.purge_expired_request_logs(now=NOW) == {}
    assert _stored_log(log).deleted is False

    with (
        patch.object(gw_retention, "runs_cloud", return_value=False),
        patch.object(rp, "_retention_deletion_worker_available", return_value=True),
    ):
        rp.apply_retention_change(
            org,
            {"data_type": "gateway_logs", "days": 14, "confirm_shortening": True},
            stored_gb_map={},
            now=NOW,
            self_hosted=True,
        )
    with (
        patch.object(gw_retention, "runs_cloud", return_value=False),
        patch.object(rp.timezone, "now", return_value=NOW + timedelta(days=6)),
    ):
        assert (
            gw_retention.purge_expired_request_logs(now=NOW + timedelta(days=6)) == {}
        )
    with (
        patch.object(gw_retention, "runs_cloud", return_value=False),
        patch.object(rp.timezone, "now", return_value=NOW + timedelta(days=8)),
    ):
        assert gw_retention.purge_expired_request_logs(now=NOW + timedelta(days=8)) == {
            str(org.id): {"request_logs": 1}
        }
    assert not AgentccRequestLog._base_manager.filter(pk=log.pk).exists()


@pytest.mark.django_db
def test_gateway_log_row_with_the_longest_window_keeps_logs_and_storage_off():
    """What the upgrade notes tell self-hosted operators: keep the row, because
    storage is on again without it, and set 3650 days to keep every log."""
    from agentcc.services.log_ingestion import _gateway_log_storage_mode

    org = Organization.objects.create(name="Storage off org")
    log = _make_request_log(org, created_at=NOW - timedelta(days=1000))
    row = OrganizationRetentionPolicy.objects.create(
        organization=org,
        data_type=RetentionDataTypeChoices.GATEWAY_LOGS,
        retention_days=3650,
        gateway_log_storage_mode="off",
    )

    with patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=False):
        gw_retention.purge_expired_request_logs(now=NOW)
        assert _stored_log(log).deleted is False
        assert _gateway_log_storage_mode(org) == "off"

        row.delete()
        assert _gateway_log_storage_mode(org) == "raw_050"


@pytest.mark.django_db
def test_failed_plan_lookup_does_not_shorten_a_saved_window():
    """With plan windows on, a contract lookup that fails must not read as the
    Developer plan and cut a saved 365 days to 14."""
    from ee.usage.models.custom_billing import OrganizationBillingContract

    org, ws, _ = _make_org_context("plan-lookup-err")
    _choose_window(org, 365)
    created_at = NOW - timedelta(days=60)
    eval_row = _make_eval_row(org, ws, created_at=created_at)
    log = _make_request_log(org, created_at=created_at)

    with (
        _plan_windows_setting_on(),
        patch.object(rp, "_retention_deletion_worker_available", return_value=True),
        patch.object(
            OrganizationBillingContract.objects,
            "filter",
            side_effect=DatabaseError("contract lookup unavailable"),
        ),
    ):
        # Readers that only show the window keep their fallback.
        assert rp.get_effective_retention_days(str(org.id), "eval_results") == 14

        with pytest.raises(dre.RetentionLookupError):
            dre.purge_expired_eval_results(now=NOW)
        with pytest.raises(gw_retention.RetentionPurgeError):
            gw_retention.purge_expired_request_logs(now=NOW)

    eval_row.refresh_from_db()
    assert eval_row.deleted is False
    assert _stored_log(log).deleted is False


def _team_plan_with_worker():
    return (
        patch.object(
            rp,
            "resolve_org_plan_config",
            return_value=rp.PLAN_RETENTION_CONFIGS["team"],
        ),
        patch.object(rp, "_retention_deletion_worker_available", return_value=True),
    )


@pytest.mark.django_db
@pytest.mark.parametrize("saved_days", [None, 365], ids=["no-row", "saved-365"])
def test_window_that_expires_kept_data_needs_confirmation_and_grace(saved_days):
    """On Team the page shows 30 days without a row, and 90 for a saved 365. The
    jobs expire nothing and go by 365. So 90 is a shortening in both cases."""
    org, ws, _ = _make_org_context("team-90")
    if saved_days is not None:
        OrganizationRetentionPolicy.objects.create(
            organization=org,
            data_type=RetentionDataTypeChoices.EVAL_RESULTS,
            retention_days=saved_days,
            days_saved_at=NOW,
        )
    eval_row = _make_eval_row(org, ws, created_at=NOW - timedelta(days=100))
    choice = {"data_type": "eval_results", "days": 90}

    team, worker = _team_plan_with_worker()
    with team, worker:
        preview = rp.preview_retention_change(org, choice, stored_gb_map={}, now=NOW)
        assert preview["requires_confirmation"] is True
        assert preview["retention"]["grace_days"] == 7
        assert preview["retention"]["deletes_on"] == "2026-12-24"

        with pytest.raises(rp.RetentionPolicyError) as refused:
            rp.apply_retention_change(org, choice, stored_gb_map={}, now=NOW)
        assert refused.value.code == "shortening_confirmation_required"

        rp.apply_retention_change(
            org, {**choice, "confirm_days": 90}, stored_gb_map={}, now=NOW
        )
        dre.purge_expired_eval_results(now=NOW + timedelta(days=6))
        eval_row.refresh_from_db()
        assert eval_row.deleted is False

        after_grace = dre.purge_expired_eval_results(now=NOW + timedelta(days=8))

    assert after_grace == {str(org.id): {"eval_results": 1}}


@pytest.mark.django_db
def test_cancelling_the_first_window_chooses_no_window():
    """The page cancels a pending change by sending back the days it shows. Those
    are the plan's here, and must not be saved as a choice."""
    org, ws, _ = _make_org_context("cancel-first")
    eval_row = _make_eval_row(org, ws, created_at=NOW - timedelta(days=100))

    team, worker = _team_plan_with_worker()
    with team, worker:
        rp.apply_retention_change(
            org,
            {"data_type": "eval_results", "days": 90, "confirm_days": 90},
            stored_gb_map={},
            now=NOW,
        )
        summary = rp.apply_retention_change(
            org,
            {"data_type": "eval_results", "days": 30},
            stored_gb_map={},
            now=NOW + timedelta(days=1),
        )
        assert summary["policies"]["eval_results"]["pending_change"] is None
        assert summary["retention_days"]["eval_results"] == 30
        assert dre.purge_expired_eval_results(now=NOW + timedelta(days=30)) == {}

    eval_row.refresh_from_db()
    assert eval_row.deleted is False


@pytest.mark.django_db
def test_link_to_a_refused_object_in_our_bucket_is_kept():
    """A recording under a key we refuse as not owned is not deleted, so its link
    stays and is counted. A link to somebody else's storage is cleared."""
    org, ws, user = _make_org_context("refused-key")
    _choose_window(org, 30)
    call, snapshot = _make_sim_call_and_snapshot(
        org, ws, user, created_at=NOW - timedelta(days=60)
    )
    refused = (
        "https://storage.googleapis.com/fi-uploads/"
        f"call-recordings/{org.id}/vapi/{uuid.uuid4()}/combined.wav"
    )
    CallExecution.no_workspace_objects.filter(pk=call.pk).update(
        recording_url=refused,
        stereo_recording_url="https://provider.example/recordings/stereo.wav",
    )

    with _storage() as storage:
        result = dre.purge_expired_simulation_recordings(now=NOW)

    assert result[str(org.id)] == {
        "scrubbed_rows": 2,
        "deleted_objects": 1,
        "kept_objects": 1,
    }
    assert storage.remove_object.call_count == 1
    call.refresh_from_db()
    snapshot.refresh_from_db()
    assert call.recording_url == refused
    assert call.stereo_recording_url == ""
    assert call.recording_available is True
    assert snapshot.recording_url == ""
