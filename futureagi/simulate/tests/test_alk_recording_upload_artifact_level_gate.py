"""ALK recording uploads, by the artifact level of the call's run.

Where the hosted harness environment that owns a run keeps no recordings, a
recording upload for one of its calls is refused with a neutral 400, whoever
sends it, and nothing is stored: no object is written and the call's
recording fields and artifact map are left as they were. A run kept at a
level that keeps recordings, and a run no environment owns, still take it.
A call outside the caller's scope answers as a missing call, as before, so
the refusal says nothing about another tenant's run.
"""

import hashlib
import json
import uuid
from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone

from accounts.models import Organization
from model_hub.models.choices import StatusType
from simulate.models import (
    AgentDefinition,
    HostedHarnessJob,
    RunTest,
    Scenarios,
    SimulatorAgent,
)
from simulate.models.test_execution import CallExecution
from simulate.services.alk_simulate_ingestion import (
    RECORDING_NOT_KEPT_REFUSAL,
    ALKSimulateCallNotFoundError,
    ALKSimulateRecordingsNotKeptError,
    store_alk_recording,
)

ALK_BASE = "/simulate/api/alk-simulate"
INTERNAL_SECRET = "artifact-level-internal-secret"
NO_RECORDING_LEVELS = ("metadata-only", "traces")
RECORDING_LEVELS = ("traces-and-recordings", "full")
KINDS = ("combined", "stereo", "customer", "assistant")
AUDIO = b"RIFFartifact-level-audio"
STORED_URL = "https://storage.example.test/alk-sim/recordings/call.wav"


@pytest.fixture
def agent_definition(db, organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="ALK Artifact Level Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+12813716796",
        inbound=True,
        description="Agent under test for ALK recording uploads",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.fixture
def simulator_agent(db, organization, workspace):
    return SimulatorAgent.objects.create(
        name="ALK Artifact Level Simulator",
        prompt="You are a customer.",
        voice_provider="livekit",
        voice_name="alk-simulator",
        model="gpt-4o",
        initial_message="Hi!",
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def scenario(db, organization, workspace, agent_definition, simulator_agent):
    return Scenarios.objects.create(
        name="ALK Artifact Level Scenario",
        description="Scenario for ALK recording uploads",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
        status=StatusType.COMPLETED.value,
    )


@pytest.fixture
def run_test(db, organization, workspace, agent_definition, scenario, simulator_agent):
    rt = RunTest.objects.create(
        name="ALK Artifact Level Run Test",
        description="Run for ALK recording uploads",
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=workspace,
    )
    rt.scenarios.add(scenario)
    return rt


@pytest.fixture(autouse=True)
def _patch_side_effects():
    """No-op the async dispatch and websocket so the service runs inline."""
    with (
        patch("simulate.services.alk_simulate_ingestion.notify_simulation_update"),
        patch(
            "simulate.services.test_executor._run_simulate_evaluations_task.apply_async"
        ),
        patch("simulate.tasks.chat_sim.monitor_test_execution_for_chat.apply_async"),
        patch("simulate.tasks.alk_sim.calculate_alk_voice_csat_score.apply_async"),
    ):
        yield


def _sdk_call(client, run_test):
    """The one call of an SDK run of ``run_test``, allocated through the API."""
    start = client.post(
        f"{ALK_BASE}/run-tests/{run_test.id}/test-executions/", {}, format="json"
    )
    assert start.status_code == 200, start.content
    execution_id = start.json()["result"]["test_execution_id"]
    batch = client.post(
        f"{ALK_BASE}/test-executions/{execution_id}/batch/", {}, format="json"
    )
    assert batch.status_code == 200, batch.content
    call_id = batch.json()["result"]["call_execution_ids"][0]
    return CallExecution.objects.get(id=call_id)


def _own(run_test, level):
    """Have a harness environment at ``level`` own ``run_test``."""
    return HostedHarnessJob.no_workspace_objects.create(
        organization=run_test.organization,
        workspace=run_test.workspace,
        run_id=uuid.uuid4(),
        idempotency_key=uuid.uuid4().hex,
        request_digest=uuid.uuid4().hex,
        schema_version="futureagi.harness-job.v1",
        payload={},
        state=HostedHarnessJob.State.COMPLETED,
        seed=1,
        scenario_count=1,
        artifact_level=level,
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        run_test=run_test,
    )


@contextmanager
def _storage():
    """Object storage stood in for; yields the patched client factory."""
    with (
        patch(
            "simulate.services.alk_simulate_ingestion.get_storage_client",
            return_value=MagicMock(),
        ) as get_client,
        patch(
            "simulate.services.alk_simulate_ingestion.get_object_url",
            return_value=STORED_URL,
        ),
    ):
        yield get_client


def _upload(client, call_id, **fields):
    return client.post(
        f"{ALK_BASE}/call-executions/{call_id}/recording/",
        {"file": SimpleUploadedFile("call.wav", AUDIO), **fields},
        format="multipart",
    )


def _recording_state(call):
    call.refresh_from_db()
    return (
        call.recording_url,
        call.stereo_recording_url,
        call.recording_available,
        (call.call_metadata or {}).get("alk_recording_artifacts"),
    )


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestRecordingUploadArtifactLevelGate:
    @pytest.mark.parametrize("kind", KINDS)
    @pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
    def test_a_run_that_keeps_no_recordings_takes_none(
        self, auth_client, run_test, level, kind
    ):
        call = _sdk_call(auth_client, run_test)
        _own(run_test, level)
        before = _recording_state(call)

        with _storage() as get_client:
            response = _upload(auth_client, call.id, kind=kind)

        assert response.status_code == 400, response.content
        body = json.dumps(response.json())
        assert RECORDING_NOT_KEPT_REFUSAL in body
        assert level not in body
        get_client.assert_not_called()
        assert _recording_state(call) == before
        assert "alk_recording_artifacts" not in call.call_metadata

    @pytest.mark.parametrize("level", (*RECORDING_LEVELS, None))
    def test_a_run_that_keeps_recordings_still_takes_them(
        self, auth_client, run_test, level
    ):
        call = _sdk_call(auth_client, run_test)
        if level is not None:
            _own(run_test, level)

        with _storage() as get_client:
            response = _upload(auth_client, call.id)

        assert response.status_code == 200, response.content
        assert response.json()["result"]["recording_url"] == STORED_URL
        get_client.return_value.put_object.assert_called_once()
        call.refresh_from_db()
        assert call.recording_url == STORED_URL
        assert call.recording_available is True
        artifact = call.call_metadata["alk_recording_artifacts"]["combined"]
        assert artifact["sha256"] == hashlib.sha256(AUDIO).hexdigest()

    def test_a_deleted_environment_still_refuses_its_runs_recordings(
        self, auth_client, run_test
    ):
        call = _sdk_call(auth_client, run_test)
        job = _own(run_test, "traces")
        HostedHarnessJob._base_manager.filter(id=job.id).update(deleted=True)
        before = _recording_state(call)

        with _storage() as get_client:
            response = _upload(auth_client, call.id)

        assert response.status_code == 400, response.content
        assert RECORDING_NOT_KEPT_REFUSAL in json.dumps(response.json())
        get_client.assert_not_called()
        assert _recording_state(call) == before

    def test_the_same_bytes_again_get_no_stored_link_back(self, auth_client, run_test):
        # A recording stored before the run's level was checked: a retry of
        # the same bytes is refused rather than handed the stored link.
        call = _sdk_call(auth_client, run_test)
        digest = hashlib.sha256(AUDIO).hexdigest()
        metadata = dict(call.call_metadata or {})
        metadata["alk_recording_artifacts"] = {
            "combined": {
                "sha256": digest,
                "object_key": f"alk-sim/recordings/{call.id}/combined/{digest}.wav",
                "recording_url": STORED_URL,
            }
        }
        CallExecution.objects.filter(id=call.id).update(call_metadata=metadata)
        _own(run_test, "metadata-only")
        before = _recording_state(call)

        with _storage() as get_client:
            response = _upload(auth_client, call.id, sha256=digest)

        assert response.status_code == 400, response.content
        body = json.dumps(response.json())
        assert RECORDING_NOT_KEPT_REFUSAL in body
        assert STORED_URL not in body
        get_client.assert_not_called()
        assert _recording_state(call) == before

    def test_the_internal_runner_is_refused_too(
        self, auth_client, api_client, run_test
    ):
        call = _sdk_call(auth_client, run_test)
        _own(run_test, "traces")
        before = _recording_state(call)
        api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {INTERNAL_SECRET}")

        with (
            override_settings(INTERNAL_API_SECRET=INTERNAL_SECRET),
            _storage() as get_client,
        ):
            response = _upload(api_client, call.id)

        assert response.status_code == 400, response.content
        assert RECORDING_NOT_KEPT_REFUSAL in json.dumps(response.json())
        get_client.assert_not_called()
        assert _recording_state(call) == before

    def test_a_level_that_cannot_be_read_stores_nothing(self, auth_client, run_test):
        call = _sdk_call(auth_client, run_test)
        _own(run_test, "full")
        before = _recording_state(call)

        with (
            patch(
                "simulate.services.harness_evals.harness_artifact_level",
                side_effect=RuntimeError("level lookup failed"),
            ) as level,
            _storage() as get_client,
        ):
            response = _upload(auth_client, call.id)

        assert response.status_code == 500, response.content
        assert "level lookup failed" not in json.dumps(response.json())
        level.assert_called_once_with(run_test.id)
        get_client.assert_not_called()
        assert _recording_state(call) == before

    def test_the_service_checks_the_caller_s_scope_before_the_level(
        self, auth_client, run_test
    ):
        call = _sdk_call(auth_client, run_test)
        _own(run_test, "metadata-only")
        # No longer marked for an ALK runner, so not a call an SDK caller may
        # write: that answer, a missing call, comes before the level's.
        CallExecution.objects.filter(id=call.id).update(call_metadata={})

        with _storage() as get_client:
            with pytest.raises(ALKSimulateCallNotFoundError):
                store_alk_recording(call, ContentFile(AUDIO), sdk_caller=True)
            with pytest.raises(ALKSimulateRecordingsNotKeptError):
                store_alk_recording(call, ContentFile(AUDIO))

        get_client.assert_not_called()

    def test_another_organization_s_call_answers_as_a_missing_one(
        self, auth_client, run_test
    ):
        call = _sdk_call(auth_client, run_test)
        other = Organization.objects.create(name="Another tenant")
        RunTest.no_workspace_objects.filter(id=run_test.id).update(
            organization=other, workspace=None
        )
        run_test.refresh_from_db()
        _own(run_test, "traces")
        before = _recording_state(call)

        with _storage() as get_client:
            response = _upload(auth_client, call.id)
            missing = _upload(auth_client, uuid.uuid4())

        assert response.status_code == missing.status_code == 404, response.content
        assert response.json() == missing.json()
        assert RECORDING_NOT_KEPT_REFUSAL not in json.dumps(response.json())
        get_client.assert_not_called()
        assert _recording_state(call) == before
