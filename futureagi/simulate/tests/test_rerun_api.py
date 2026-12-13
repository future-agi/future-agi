"""
API tests for Test Execution Rerun endpoints.

Tests cover:
- CallExecutionRerunView: POST /simulate/test-executions/<uuid>/rerun-calls/
- TestExecutionRerunView: POST /simulate/run-tests/<uuid>/rerun-test-executions/
"""

import uuid
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.db import OperationalError
from django.test import override_settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import status

from accounts.models.workspace import Workspace
from model_hub.models.choices import DatasetSourceChoices, SourceChoices, StatusType
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate
from simulate.models import (
    AgentDefinition,
    HostedHarnessJob,
    Scenarios,
    SimulateEvalConfig,
)
from simulate.models.run_test import CreateCallExecution, RunTest
from simulate.models.simulator_agent import SimulatorAgent
from simulate.models.test_execution import (
    CallExecution,
    CallExecutionSnapshot,
    EvalExplanationSummaryStatus,
    TestExecution,
)
from simulate.services.harness_run_evals import queue_eval_for_finished_calls

# ============================================================================
# Fixtures
# ============================================================================


@pytest.fixture
def agent_definition(db, organization, workspace):
    """Create a test agent definition."""
    return AgentDefinition.objects.create(
        agent_name="Test Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+1234567890",
        inbound=True,
        description="Test agent for simulation",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.fixture
def simulator_agent(db, organization, workspace):
    """Create a test simulator agent."""
    return SimulatorAgent.objects.create(
        name="Test Simulator Agent",
        prompt="You are a test simulator agent.",
        voice_provider="elevenlabs",
        voice_name="marissa",
        model="gpt-4",
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def dataset_for_scenario(db, organization, user, workspace):
    """Create a dataset for scenarios."""
    dataset = Dataset.no_workspace_objects.create(
        name="Test Dataset",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.SCENARIO.value,
    )
    col = Column.objects.create(
        dataset=dataset,
        name="situation",
        data_type="text",
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order = [str(col.id)]
    dataset.save()

    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(dataset=dataset, column=col, row=row, value="Test situation")

    return dataset


@pytest.fixture
def scenario(db, organization, workspace, dataset_for_scenario, agent_definition):
    """Create a test scenario."""
    return Scenarios.objects.create(
        name="Test Scenario",
        description="Test scenario description",
        source="Test source",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        dataset=dataset_for_scenario,
        agent_definition=agent_definition,
        status=StatusType.COMPLETED.value,
    )


@pytest.fixture
def run_test(db, organization, workspace, agent_definition, scenario, simulator_agent):
    """Create a test run test."""
    rt = RunTest.objects.create(
        name="Test Run",
        description="Test run description",
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=workspace,
    )
    rt.scenarios.add(scenario)
    return rt


@pytest.fixture
def test_execution(db, run_test, simulator_agent, agent_definition):
    """Create a test execution."""
    return TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=2,
        simulator_agent=simulator_agent,
        agent_definition=agent_definition,
    )


@pytest.fixture
def call_execution(db, test_execution, scenario):
    """Create a completed call execution."""
    return CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        phone_number="+1234567890",
        status=CallExecution.CallStatus.COMPLETED,
        service_provider_call_id="vapi-test-123",
        eval_outputs={"eval1": {"score": 0.9}},
        call_metadata={
            "base_prompt": "You are a test agent",
            "voice_settings": {"provider": "elevenlabs"},
            "call_direction": "inbound",
            "eval_started": True,
            "eval_completed": True,
        },
    )


@pytest.fixture
def call_execution_2(db, test_execution, scenario):
    """Create a second completed call execution."""
    return CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        phone_number="+1234567890",
        status=CallExecution.CallStatus.COMPLETED,
        service_provider_call_id="vapi-test-456",
        eval_outputs={"eval1": {"score": 0.7}},
        call_metadata={
            "base_prompt": "You are a test agent",
            "voice_settings": {"provider": "elevenlabs"},
            "call_direction": "inbound",
            "eval_started": True,
            "eval_completed": True,
        },
    )


@pytest.fixture
def test_execution_2(db, run_test, simulator_agent, agent_definition):
    """Create a second test execution."""
    return TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=1,
        simulator_agent=simulator_agent,
        agent_definition=agent_definition,
    )


@pytest.fixture
def call_execution_te2(db, test_execution_2, scenario):
    """Create a call execution for test_execution_2."""
    return CallExecution.objects.create(
        test_execution=test_execution_2,
        scenario=scenario,
        phone_number="+1234567890",
        status=CallExecution.CallStatus.COMPLETED,
        service_provider_call_id="vapi-test-789",
        eval_outputs={"eval1": {"score": 0.8}},
        call_metadata={
            "base_prompt": "You are a test agent",
            "voice_settings": {"provider": "elevenlabs"},
            "call_direction": "inbound",
            "eval_started": True,
            "eval_completed": True,
        },
    )


def customer_cost_breakdown(scale=1):
    return {
        "stt": {"duration": 60 * scale, "cost": 0.01 * scale},
        "llm": {
            "prompt_tokens": 100 * scale,
            "completion_tokens": 50 * scale,
            "cost": 0.03 * scale,
        },
        "tts": {"characters": 200 * scale, "cost": 0.05 * scale},
    }


def _actor_turn(call_execution):
    """One actor turn on the call: who spoke it is kept beside the transcript row."""
    from simulate.models import CallTranscriptActor
    from simulate.models.test_execution import CallTranscript

    row = CallTranscript.objects.create(
        call_execution=call_execution,
        speaker_role=CallTranscript.SpeakerRole.ACTOR,
        content="Add a stop.",
    )
    CallTranscriptActor.objects.create(
        transcript=row, speaker_name="Rowan", actor_id="friend"
    )


def _snapshot_actor_turns(call_execution):
    from simulate.models import CallTranscriptActor

    snapshot = CallExecutionSnapshot.objects.get(call_execution=call_execution)
    return [
        (one["speaker_role"], one.get("speaker_name"), one.get("actor_id"))
        for one in snapshot.transcripts
        if one["speaker_role"] == "actor"
    ], CallTranscriptActor.objects.filter(
        transcript__call_execution=call_execution
    ).exists()


# ============================================================================
# CallExecutionRerunView Tests (existing endpoint)
# ============================================================================


def _attempt_keys():
    from simulate.constants.hosted_harness import TRIAL_STATE_KEY
    from simulate.services.hosted_harness_ingestion import WORLD_ACTIONS_KEY

    return {
        TRIAL_STATE_KEY: {"state_changes": [{"who": "agent", "committed": 1}]},
        WORLD_ACTIONS_KEY: [{"actor_id": "a1", "action": "approve"}],
        "hosted_harness_receipt": {"sub_goals": [{"name": "s", "passed": True}]},
    }


def _with_attempt_keys(call):
    CallExecution.objects.filter(id=call.id).update(
        call_metadata={**(call.call_metadata or {}), **_attempt_keys()}
    )


@pytest.mark.integration
@pytest.mark.api
class TestCallExecutionRerunView:
    """Tests for POST /simulate/test-executions/<uuid>/rerun-calls/"""

    URL_TEMPLATE = "/simulate/test-executions/{}/rerun-calls/"

    @patch("simulate.temporal.client.rerun_call_executions")
    def test_rerun_eval_only_select_all(
        self,
        mock_rerun,
        auth_client,
        test_execution,
        call_execution,
        call_execution_2,
    ):
        """Test eval_only rerun with select_all=True."""
        mock_rerun.return_value = {"workflow_id": "test-workflow-id", "merged": False}
        url = self.URL_TEMPLATE.format(test_execution.id)
        response = auth_client.post(
            url,
            {"rerun_type": "eval_only", "select_all": True},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["rerun_type"] == "eval_only"
        assert data["success_count"] == 2
        assert data["failure_count"] == 0
        assert len(data["successful_reruns"]) == 2

        # Verify Temporal workflow was started
        assert mock_rerun.call_count == 1

        # Verify snapshots were created
        assert CallExecutionSnapshot.objects.count() == 2

        # Verify test execution status updated
        test_execution.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.EVALUATING

    @patch("simulate.temporal.client.rerun_call_executions")
    def test_rerun_eval_only_specific_ids(
        self,
        mock_rerun,
        auth_client,
        test_execution,
        call_execution,
        call_execution_2,
    ):
        """Test eval_only rerun with specific call_execution_ids."""
        mock_rerun.return_value = {"workflow_id": "test-workflow-id", "merged": False}
        url = self.URL_TEMPLATE.format(test_execution.id)
        response = auth_client.post(
            url,
            {
                "rerun_type": "eval_only",
                "call_execution_ids": [str(call_execution.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["success_count"] == 1
        assert str(call_execution.id) in data["successful_reruns"]

    @patch("simulate.temporal.client.rerun_call_executions")
    def test_an_evals_only_rerun_keeps_the_attempt_s_trial_and_receipt(
        self, mock_rerun, auth_client, test_execution, call_execution
    ):
        mock_rerun.return_value = {"workflow_id": "test-workflow-id", "merged": False}
        _with_attempt_keys(call_execution)
        response = auth_client.post(
            self.URL_TEMPLATE.format(test_execution.id),
            {"rerun_type": "eval_only", "call_execution_ids": [str(call_execution.id)]},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        call_execution.refresh_from_db()
        # Re-scoring the same attempt: its trial, world actions and receipt stay on the call.
        for key, value in _attempt_keys().items():
            assert call_execution.call_metadata[key] == value

    @pytest.mark.parametrize("chosen", ["select_all", "one_row"])
    @patch("simulate.temporal.client.rerun_call_executions")
    def test_an_evals_only_rerun_keeps_the_harness_sub_goal_results(
        self, mock_rerun, chosen, auth_client, test_execution, call_execution
    ):
        # The harness's own sub-goal verdicts share `eval_outputs` with the platform evals; only the
        # platform evals are re-run, so only theirs may be cleared.
        mock_rerun.return_value = {"workflow_id": "test-workflow-id", "merged": False}
        harness = {
            "name": "refund_outcome_communicated",
            "output": "Passed",
            "status": "completed",
            "source": "harness",
        }
        call_execution.eval_outputs = {
            "h1": harness,
            "p1": {"name": "coherence", "output": 1.0, "status": "completed"},
        }
        call_execution.save(update_fields=["eval_outputs"])

        # The whole run, or one row picked in the chats table: the same view, the same rule.
        picked = (
            {"select_all": True}
            if chosen == "select_all"
            else {"call_execution_ids": [str(call_execution.id)]}
        )
        response = auth_client.post(
            self.URL_TEMPLATE.format(test_execution.id),
            {"rerun_type": "eval_only", **picked},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        call_execution.refresh_from_db()
        assert call_execution.eval_outputs["h1"] == harness
        assert "p1" not in call_execution.eval_outputs

    @patch(
        "simulate.temporal.client.rerun_call_executions",
        side_effect=TimeoutError("temporal dispatch timed out"),
    )
    def test_rerun_eval_only_tolerates_dispatch_failure(
        self,
        mock_rerun,
        auth_client,
        test_execution,
        call_execution,
    ):
        url = self.URL_TEMPLATE.format(test_execution.id)
        response = auth_client.post(
            url,
            {
                "rerun_type": "eval_only",
                "call_execution_ids": [str(call_execution.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["success_count"] == 0
        assert data["failure_count"] == 1
        assert data["failed_reruns"][0]["call_execution_id"] == str(call_execution.id)
        assert "temporal dispatch timed out" in data["failed_reruns"][0]["error"]
        assert data["dispatch_error"] == "temporal dispatch timed out"
        assert "async dispatch failed" in data["message"]
        mock_rerun.assert_called_once()

        test_execution.refresh_from_db()
        call_execution.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.COMPLETED
        assert test_execution.picked_up_by_executor is False
        assert (
            test_execution.execution_metadata["rerun_dispatch_failed"]
            == "temporal dispatch timed out"
        )
        assert call_execution.eval_outputs == {"eval1": {"score": 0.9}}
        assert call_execution.call_metadata["eval_completed"] is True

    @pytest.mark.requires_ee
    @patch("simulate.temporal.client.rerun_call_executions")
    def test_rerun_call_and_eval_select_all(
        self, mock_rerun, auth_client, test_execution, call_execution
    ):
        """Test call_and_eval rerun with select_all=True."""
        mock_rerun.return_value = {"workflow_id": "test-workflow-id", "merged": False}
        url = self.URL_TEMPLATE.format(test_execution.id)
        response = auth_client.post(
            url,
            {"rerun_type": "call_and_eval", "select_all": True},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["rerun_type"] == "call_and_eval"
        assert data["success_count"] == 1

        # Verify test execution status updated - RUNNING because Temporal workflow started
        test_execution.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.RUNNING

    @pytest.mark.requires_ee
    @patch("simulate.temporal.client.rerun_call_executions")
    def test_rerun_call_and_eval_keeps_who_spoke_each_actor_turn(
        self, mock_rerun, auth_client, test_execution, call_execution
    ):
        mock_rerun.return_value = {"workflow_id": "test-workflow-id", "merged": False}
        _actor_turn(call_execution)
        response = auth_client.post(
            self.URL_TEMPLATE.format(test_execution.id),
            {"rerun_type": "call_and_eval", "select_all": True},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        turns, left_behind = _snapshot_actor_turns(call_execution)
        assert turns == [("actor", "Rowan", "friend")]
        assert not left_behind

    @pytest.mark.requires_ee
    @override_settings(HARNESS_PROVIDER="sandbox")
    @patch(
        "simulate.services.harness_credentials.credentials_for_rerun",
        return_value=({"LIVEKIT_URL": "wss://example.invalid"}, {}),
    )
    @patch("simulate.services.harness_sandbox.HarnessSandboxClient.rerun")
    def test_repository_harness_rerun_restarts_saved_environment_without_resetting_calls(
        self,
        rerun_saved_job,
        _saved_credentials,
        auth_client,
        test_execution,
        call_execution,
    ):
        job_id = uuid.uuid4()
        # Repository registrations may use a generic TEXT shell even when the
        # authoritative ALK contract is voice. That shell must not block the
        # saved environment rerun.
        agent = test_execution.run_test.agent_definition
        agent.agent_type = AgentDefinition.AgentTypeChoices.TEXT
        agent.save(update_fields=["agent_type"])
        HostedHarnessJob.no_workspace_objects.create(
            id=job_id,
            organization=test_execution.run_test.organization,
            workspace=test_execution.run_test.workspace,
            run_id=uuid.uuid4(),
            idempotency_key=f"rerun-{job_id}",
            request_digest=f"sha256:{'0' * 64}",
            schema_version="1.4",
            payload={},
            state=HostedHarnessJob.State.COMPLETED,
            seed=1,
            scenario_count=1,
            artifact_level="standard",
            max_artifact_bytes=1,
            deadline_at=timezone.now() + timedelta(hours=1),
            run_test=test_execution.run_test,
            test_execution=test_execution,
        )
        rerun_saved_job.return_value = {
            "status": {"stage": "queued", "detail": "waiting to restart"}
        }
        original_metadata = dict(call_execution.call_metadata)

        response = auth_client.post(
            self.URL_TEMPLATE.format(test_execution.id),
            {
                "rerun_type": "call_and_eval",
                "select_all": True,
                "environment_values": {"LIVEKIT_URL": "wss://example.invalid"},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_202_ACCEPTED
        assert response.json()["harness_job_id"] == str(job_id)
        rerun_saved_job.assert_called_once_with(
            str(job_id),
            {
                "environment_values": {"LIVEKIT_URL": "wss://example.invalid"},
                "secret_refs": {},
                "only": [],
            },
        )
        call_execution.refresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.COMPLETED
        assert call_execution.call_metadata == original_metadata


@pytest.mark.integration
@pytest.mark.api
class TestRerunParallelismAdmission:
    """A saved W>1 job must re-cross the register_attempt admission gate on rerun.

    register_attempt is the single chokepoint every re-admission path shares
    (C4 §4 pin ii / §5, decision D23): a saved W=4 job reruns at W=1 whenever the
    flag/digest no longer qualify, and the stored requested value is preserved so
    a later rerun re-evaluates honestly against the then-current flag/digest.
    """

    @staticmethod
    def _saved_w4_job(organization, workspace):
        return HostedHarnessJob.no_workspace_objects.create(
            id=uuid.uuid4(),
            organization=organization,
            workspace=workspace,
            run_id=uuid.uuid4(),
            idempotency_key=f"parallel-{uuid.uuid4()}",
            request_digest=f"sha256:{'0' * 64}",
            schema_version="futureagi.harness-job.v1",
            payload={
                "source": {"kind": "remote", "endpoint": "https://agent.example.com"},
                "scenario_count": 4,
                "runtime": {
                    "parallelism": 4,
                    "cpu_units": 8,
                    "max_duration_seconds": 600,
                },
                "metadata": {},
            },
            state=HostedHarnessJob.State.COMPLETED,
            seed=1,
            scenario_count=4,
            artifact_level="standard",
            max_artifact_bytes=1,
            deadline_at=timezone.now() + timedelta(hours=1),
        )

    @override_settings(
        HARNESS_PARALLELISM_ENABLED=False,
        HARNESS_PARALLEL_SNAPSHOT_DIGESTS=[],
        ALK_DAYTONA_DOCKERFILE="",
    )
    def test_saved_w4_job_reruns_at_w1_when_flag_off(self, db, organization, workspace):
        from simulate.services.hosted_harness import register_attempt

        job = self._saved_w4_job(organization, workspace)
        # A rerun re-registers an attempt through the SAME chokepoint.
        register_attempt(job.id, endpoint_base_url="https://platform.example")
        job.refresh_from_db()
        assert job.payload["metadata"]["parallelism_clamped"] == {
            "requested": 4,
            "admitted": 1,
        }
        # Requested value preserved -> a later rerun can re-qualify.
        assert job.payload["runtime"]["parallelism"] == 4

    @override_settings(
        HARNESS_PARALLELISM_ENABLED=True,
        HARNESS_PARALLEL_SNAPSHOT_DIGESTS=["sha256:certified"],
        ALK_DAYTONA_DOCKERFILE="",
    )
    def test_saved_w4_job_reruns_at_w4_when_flag_and_digest_qualify(
        self, db, organization, workspace
    ):
        from simulate.services.hosted_harness import register_attempt

        job = self._saved_w4_job(organization, workspace)
        register_attempt(
            job.id,
            endpoint_base_url="https://platform.example",
            snapshot_digest="sha256:certified",
        )
        job.refresh_from_db()
        assert "parallelism_clamped" not in job.payload["metadata"]
        assert job.payload["runtime"]["parallelism"] == 4


@pytest.mark.integration
@pytest.mark.api
class TestRepositoryRunAgainView:
    """The simulation header and grid must share the repository lifecycle."""

    URL_TEMPLATE = "/simulate/test-executions/{}/rerun-calls/"

    @override_settings(HARNESS_PROVIDER="sandbox")
    @patch("simulate.views.run_test._voice_sim_gate_response", return_value=None)
    @patch(
        "simulate.services.harness_credentials.credentials_for_rerun",
        return_value=({}, {}),
    )
    @patch("simulate.services.harness_sandbox.HarnessSandboxClient.rerun")
    def test_run_again_restarts_saved_harness_instead_of_creating_pending_execution(
        self,
        rerun_saved_job,
        _saved_credentials,
        _voice_gate,
        auth_client,
        run_test,
        test_execution,
        scenario,
    ):
        job_id = uuid.uuid4()
        run_test.agent_definition.agent_type = AgentDefinition.AgentTypeChoices.TEXT
        run_test.agent_definition.save(update_fields=["agent_type"])
        test_execution.execution_metadata = {"harness_job_id": str(job_id)}
        test_execution.scenario_ids = [str(scenario.id)]
        test_execution.save(update_fields=["execution_metadata", "scenario_ids"])
        rerun_saved_job.return_value = {"status": {"stage": "queued"}}
        execution_count = TestExecution.objects.count()

        response = auth_client.post(
            f"/simulate/run-tests/{run_test.id}/execute/",
            {"scenario_ids": [str(scenario.id)]},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["status"] == "queued"
        assert TestExecution.objects.count() == execution_count
        rerun_saved_job.assert_called_once_with(
            str(job_id),
            {"environment_values": {}, "secret_refs": {}, "only": []},
        )

    @pytest.mark.requires_ee
    @patch("simulate.views.run_test._hosted_execution_eligible", return_value=False)
    @patch(
        "simulate.temporal.client.rerun_call_executions",
        side_effect=TimeoutError("temporal dispatch timed out"),
    )
    def test_rerun_call_and_eval_marks_failed_when_dispatch_fails(
        self,
        mock_rerun,
        _native_execution,
        auth_client,
        test_execution,
        call_execution,
    ):
        url = self.URL_TEMPLATE.format(test_execution.id)
        response = auth_client.post(
            url,
            {
                "rerun_type": "call_and_eval",
                "call_execution_ids": [str(call_execution.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["success_count"] == 0
        assert data["failure_count"] == 1
        assert data["failed_reruns"][0]["call_execution_id"] == str(call_execution.id)
        assert "temporal dispatch timed out" in data["failed_reruns"][0]["error"]
        assert data["dispatch_error"] == "temporal dispatch timed out"
        assert "async dispatch failed" in data["message"]
        mock_rerun.assert_called_once()

        test_execution.refresh_from_db()
        call_execution.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.FAILED
        assert test_execution.picked_up_by_executor is False
        assert (
            test_execution.execution_metadata["rerun_dispatch_failed"]
            == "temporal dispatch timed out"
        )
        assert call_execution.status == CallExecution.CallStatus.FAILED
        assert "Rerun dispatch failed" in call_execution.ended_reason
        assert (
            CreateCallExecution.objects.filter(call_execution=call_execution).count()
            == 0
        )

    def test_rerun_missing_params(self, auth_client, test_execution):
        """Test rerun with neither select_all nor call_execution_ids."""
        url = self.URL_TEMPLATE.format(test_execution.id)
        response = auth_client.post(
            url,
            {"rerun_type": "eval_only"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_rerun_invalid_rerun_type(self, auth_client, test_execution):
        """Test rerun with invalid rerun_type."""
        url = self.URL_TEMPLATE.format(test_execution.id)
        response = auth_client.post(
            url,
            {"rerun_type": "invalid", "select_all": True},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @patch("simulate.temporal.client.rerun_call_executions")
    def test_rerun_rejects_unknown_fields(
        self, mock_rerun, auth_client, test_execution
    ):
        """Unknown request fields should fail before any rerun work starts."""
        url = self.URL_TEMPLATE.format(test_execution.id)
        response = auth_client.post(
            url,
            {
                "rerun_type": "eval_only",
                "select_all": True,
                "legacy_extra": "should-not-be-accepted",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["status"] is False
        assert response.data["details"]["legacy_extra"] == ["Unknown field."]
        mock_rerun.assert_not_called()

    def test_rerun_nonexistent_test_execution(self, auth_client):
        """Test rerun with non-existent test_execution_id returns error."""
        url = self.URL_TEMPLATE.format(uuid.uuid4())
        response = auth_client.post(
            url,
            {"rerun_type": "eval_only", "select_all": True},
            format="json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_rerun_unauthenticated(self, api_client, test_execution):
        """Test rerun without authentication."""
        url = self.URL_TEMPLATE.format(test_execution.id)
        response = api_client.post(
            url,
            {"rerun_type": "eval_only", "select_all": True},
            format="json",
        )

        # DRF returns 403 Forbidden for unauthenticated requests by default
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    @patch("simulate.temporal.client.rerun_call_executions")
    def test_rerun_no_call_executions(self, mock_rerun, auth_client, test_execution):
        """Test rerun when test execution has no call executions."""
        url = self.URL_TEMPLATE.format(test_execution.id)
        response = auth_client.post(
            url,
            {"rerun_type": "eval_only", "select_all": True},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST


# ============================================================================
# TestExecutionRerunView Tests (new endpoint)
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestTestExecutionRerunView:
    """Tests for POST /simulate/run-tests/<uuid>/rerun-test-executions/"""

    URL_TEMPLATE = "/simulate/run-tests/{}/rerun-test-executions/"

    @override_settings(HARNESS_PROVIDER="sandbox")
    @patch("simulate.views.run_test._voice_sim_gate_response", return_value=None)
    @patch(
        "simulate.services.harness_credentials.credentials_for_rerun",
        return_value=({}, {}),
    )
    @patch("simulate.services.harness_sandbox.HarnessSandboxClient.rerun")
    def test_grid_rerun_restarts_saved_harness_without_resetting_calls(
        self,
        rerun_saved_job,
        _saved_credentials,
        _voice_gate,
        auth_client,
        run_test,
        test_execution,
        call_execution,
    ):
        job_id = uuid.uuid4()
        run_test.agent_definition.agent_type = AgentDefinition.AgentTypeChoices.TEXT
        run_test.agent_definition.save(update_fields=["agent_type"])
        test_execution.execution_metadata = {"harness_job_id": str(job_id)}
        test_execution.save(update_fields=["execution_metadata"])
        rerun_saved_job.return_value = {"status": {"stage": "queued"}}
        original_metadata = dict(call_execution.call_metadata)

        response = auth_client.post(
            self.URL_TEMPLATE.format(run_test.id),
            {
                "rerun_type": "call_and_eval",
                "test_execution_ids": [str(test_execution.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["overall_success_count"] == 1
        rerun_saved_job.assert_called_once_with(
            str(job_id),
            {"environment_values": {}, "secret_refs": {}, "only": []},
        )
        call_execution.refresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.COMPLETED
        assert call_execution.call_metadata == original_metadata

    @patch("simulate.temporal.client.rerun_call_executions")
    def test_rerun_eval_only_select_all(
        self,
        mock_rerun,
        auth_client,
        run_test,
        test_execution,
        call_execution,
        call_execution_2,
        test_execution_2,
        call_execution_te2,
    ):
        """Test eval_only rerun with select_all=True across multiple test executions."""
        mock_rerun.return_value = {"workflow_id": "test-workflow-id", "merged": False}
        harness = {
            "name": "order_inspected",
            "output": "Passed",
            "status": "completed",
            "source": "harness",
        }
        call_execution.eval_outputs = {
            "h1": harness,
            "p1": {"name": "coherence", "output": 1.0, "status": "completed"},
        }
        call_execution.save(update_fields=["eval_outputs"])
        url = self.URL_TEMPLATE.format(run_test.id)
        response = auth_client.post(
            url,
            {"rerun_type": "eval_only", "select_all": True},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["rerun_type"] == "eval_only"
        assert data["total_test_executions"] == 2
        assert data["overall_success_count"] == 3  # 2 from te1 + 1 from te2
        assert data["overall_failure_count"] == 0
        assert len(data["results"]) == 2
        # Only the platform evals are re-run: the harness's own sub-goal result stays.
        call_execution.refresh_from_db()
        assert call_execution.eval_outputs == {"h1": harness}

        # Verify rerun_call_executions was called for each test execution
        assert mock_rerun.call_count == 2

        # Verify snapshots were created
        assert CallExecutionSnapshot.objects.count() == 3

        # Verify both test executions updated
        test_execution.refresh_from_db()
        test_execution_2.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.EVALUATING
        assert test_execution_2.status == TestExecution.ExecutionStatus.EVALUATING

    @patch("simulate.temporal.client.rerun_call_executions")
    def test_rerun_eval_only_specific_ids(
        self,
        mock_rerun,
        auth_client,
        run_test,
        test_execution,
        call_execution,
        test_execution_2,
        call_execution_te2,
    ):
        """Test eval_only rerun with specific test_execution_ids."""
        mock_rerun.return_value = {"workflow_id": "test-workflow-id", "merged": False}
        url = self.URL_TEMPLATE.format(run_test.id)
        response = auth_client.post(
            url,
            {
                "rerun_type": "eval_only",
                "test_execution_ids": [str(test_execution.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["total_test_executions"] == 1
        assert data["overall_success_count"] == 1

        # Only test_execution should be updated, not test_execution_2
        test_execution.refresh_from_db()
        test_execution_2.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.EVALUATING
        assert test_execution_2.status == TestExecution.ExecutionStatus.COMPLETED

    @patch(
        "simulate.temporal.client.rerun_call_executions",
        side_effect=TimeoutError("temporal dispatch timed out"),
    )
    def test_rerun_test_execution_tolerates_dispatch_failure(
        self,
        mock_rerun,
        auth_client,
        run_test,
        test_execution,
        call_execution,
    ):
        url = self.URL_TEMPLATE.format(run_test.id)
        response = auth_client.post(
            url,
            {
                "rerun_type": "eval_only",
                "test_execution_ids": [str(test_execution.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["overall_success_count"] == 0
        assert data["overall_failure_count"] == 1
        assert data["results"][0]["success_count"] == 0
        assert data["results"][0]["failure_count"] == 1
        assert data["results"][0]["dispatch_error"] == "temporal dispatch timed out"
        assert data["results"][0]["failed_reruns"][0]["call_execution_id"] == str(
            call_execution.id
        )
        assert (
            "temporal dispatch timed out"
            in data["results"][0]["failed_reruns"][0]["error"]
        )
        mock_rerun.assert_called_once()

        test_execution.refresh_from_db()
        call_execution.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.COMPLETED
        assert test_execution.picked_up_by_executor is False
        assert (
            test_execution.execution_metadata["rerun_dispatch_failed"]
            == "temporal dispatch timed out"
        )
        assert call_execution.eval_outputs == {"eval1": {"score": 0.9}}
        assert call_execution.call_metadata["eval_completed"] is True

    @patch("simulate.temporal.client.rerun_call_executions")
    def test_rerun_select_all_with_exclusion(
        self,
        mock_rerun,
        auth_client,
        run_test,
        test_execution,
        call_execution,
        test_execution_2,
        call_execution_te2,
    ):
        """Test select_all=True with test_execution_ids acting as exclusion list."""
        mock_rerun.return_value = {"workflow_id": "test-workflow-id", "merged": False}
        url = self.URL_TEMPLATE.format(run_test.id)
        response = auth_client.post(
            url,
            {
                "rerun_type": "eval_only",
                "select_all": True,
                "test_execution_ids": [str(test_execution.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        # Only test_execution_2 should be processed (test_execution excluded)
        assert data["total_test_executions"] == 1
        assert data["results"][0]["test_execution_id"] == str(test_execution_2.id)

    @pytest.mark.requires_ee
    @patch("simulate.temporal.client.rerun_call_executions")
    def test_rerun_call_and_eval_select_all(
        self,
        mock_rerun,
        auth_client,
        run_test,
        test_execution,
        call_execution,
        test_execution_2,
        call_execution_te2,
    ):
        """Test call_and_eval rerun with select_all=True."""
        mock_rerun.return_value = {"workflow_id": "test-workflow-id", "merged": False}
        url = self.URL_TEMPLATE.format(run_test.id)
        response = auth_client.post(
            url,
            {"rerun_type": "call_and_eval", "select_all": True},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["rerun_type"] == "call_and_eval"
        assert data["total_test_executions"] == 2
        assert data["overall_success_count"] == 2

        # Verify both test executions set to RUNNING (Temporal workflow started)
        test_execution.refresh_from_db()
        test_execution_2.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.RUNNING
        assert test_execution_2.status == TestExecution.ExecutionStatus.RUNNING

    @pytest.mark.requires_ee
    @patch("simulate.temporal.client.rerun_call_executions")
    def test_bulk_rerun_call_and_eval_snapshots_each_calls_customer_costs(
        self,
        mock_rerun,
        auth_client,
        run_test,
        test_execution,
        call_execution,
        test_execution_2,
        call_execution_te2,
    ):
        mock_rerun.return_value = {"workflow_id": "test-workflow-id", "merged": False}
        calls = (call_execution, call_execution_te2)
        for index, call in enumerate(calls, start=1):
            call.customer_cost_cents = 9 * index
            call.customer_cost_breakdown = customer_cost_breakdown(index)
            call.save(update_fields=["customer_cost_cents", "customer_cost_breakdown"])

        response = auth_client.post(
            self.URL_TEMPLATE.format(run_test.id),
            {"rerun_type": "call_and_eval", "select_all": True},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["overall_success_count"] == len(calls)
        for index, call in enumerate(calls, start=1):
            call.refresh_from_db()
            assert call.customer_cost_cents is None
            assert call.customer_cost_breakdown is None
            snapshot = CallExecutionSnapshot.objects.get(call_execution=call)
            assert snapshot.customer_cost_cents == 9 * index
            assert snapshot.customer_cost_breakdown == customer_cost_breakdown(index)

    @pytest.mark.requires_ee
    @patch("simulate.temporal.client.rerun_call_executions")
    def test_bulk_rerun_call_and_eval_keeps_who_spoke_each_actor_turn(
        self, mock_rerun, auth_client, run_test, test_execution, call_execution
    ):
        mock_rerun.return_value = {"workflow_id": "test-workflow-id", "merged": False}
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        _actor_turn(call_execution)
        with CaptureQueriesContext(connection) as queries:
            response = auth_client.post(
                self.URL_TEMPLATE.format(run_test.id),
                {
                    "rerun_type": "call_and_eval",
                    "test_execution_ids": [str(test_execution.id)],
                },
                format="json",
            )
        assert response.status_code == status.HTTP_200_OK
        # The calls are written back under a row lock, so a concurrent metadata write is not lost.
        assert any(
            "FOR UPDATE" in one["sql"] and '"simulate_call_execution"' in one["sql"]
            for one in queries.captured_queries
        )
        turns, left_behind = _snapshot_actor_turns(call_execution)
        assert turns == [("actor", "Rowan", "friend")]
        assert not left_behind
        # The bulk path keeps the closed attempt's record on the call too, by its snapshot's id.
        from simulate.services.harness_worker_states import ATTEMPTS_KEY

        call_execution.refresh_from_db()
        snapshot = CallExecutionSnapshot.objects.get(call_execution=call_execution)
        assert list(call_execution.call_metadata[ATTEMPTS_KEY]) == [str(snapshot.id)]

    @pytest.mark.requires_ee
    @patch("simulate.temporal.client.rerun_call_executions")
    def test_a_bulk_rerun_starts_each_new_attempt_without_the_earlier_worker_record(
        self,
        mock_rerun,
        auth_client,
        run_test,
        test_execution,
        call_execution,
        test_execution_2,
        call_execution_te2,
    ):
        from simulate.services.harness_worker_states import ATTEMPTS_KEY
        from simulate.services.harness_worker_timeline import worker_timeline
        from simulate.services.harness_workers import READ_KEY, WORKERS_KEY
        from simulate.tests.test_harness_workers import DECLARED, RUN, SPANS

        mock_rerun.return_value = {"workflow_id": "test-workflow-id", "merged": False}
        calls = (call_execution, call_execution_te2)
        timeline = worker_timeline(SPANS, DECLARED, run_key=RUN)
        for index, call in enumerate(calls):
            # Each call's own record: its workers carry the call's index in their names.
            record = {
                **timeline,
                "workers": [
                    {**one, "name": f"{one['name']}-{index}"}
                    for one in timeline["workers"]
                ],
                "collected_at": "2026-11-17T09:00:00+00:00",
            }
            CallExecution.objects.filter(id=call.id).update(
                call_metadata={
                    **(call.call_metadata or {}),
                    **_attempt_keys(),
                    WORKERS_KEY: record,
                    READ_KEY: {"at": "2026-11-17T09:00:00+00:00", "failed": False},
                }
            )

        from simulate.views import run_test as run_test_view

        snapshot_of = run_test_view.call_snapshot

        def snapshot_then_written(call):
            # A worker read lands on the row after the rerun loaded it.
            CallExecution.objects.filter(id=call.id).update(
                call_metadata={**(call.call_metadata or {}), "written_meanwhile": True}
            )
            return snapshot_of(call)

        with patch.object(run_test_view, "call_snapshot", snapshot_then_written):
            response = auth_client.post(
                self.URL_TEMPLATE.format(run_test.id),
                {"rerun_type": "call_and_eval", "select_all": True},
                format="json",
            )
        assert response.status_code == status.HTTP_200_OK

        for index, call in enumerate(calls):
            call.refresh_from_db()
            assert call.call_metadata["written_meanwhile"] is True
            # The new attempt starts with none of the earlier attempt's own keys.
            assert not {WORKERS_KEY, READ_KEY, *_attempt_keys()} & set(
                call.call_metadata
            )
            url = f"/simulate/v3/call-executions/{call.id}/workers/"
            # The new attempt has not ended: no record yet, never the earlier attempt's.
            assert auth_client.get(url).status_code == status.HTTP_204_NO_CONTENT
            snapshot = CallExecutionSnapshot.objects.get(call_execution=call)
            earlier = auth_client.get(url, {"attempt": str(snapshot.id)})
            assert earlier.status_code == status.HTTP_200_OK, earlier.content
            assert {one["name"] for one in earlier.json()["workers"]} == {
                f"{one['name']}-{index}" for one in timeline["workers"]
            }
            # The earlier attempt keeps its trial for its own World view, and its receipt's sub-goals.
            detail = auth_client.get(f"/simulate/v3/call-executions/{call.id}/").json()
            [attempt] = detail.get("result", detail)["earlier_attempts"]
            assert attempt["trial_state"]["state_changes"][0]["who"] == "agent"
            kept = call.call_metadata[ATTEMPTS_KEY][str(snapshot.id)]
            assert (
                kept["hosted_harness_receipt"]
                == _attempt_keys()["hosted_harness_receipt"]
            )

    @patch("simulate.temporal.client.rerun_call_executions")
    def test_a_bulk_evals_only_rerun_keeps_the_attempt_s_trial_and_receipt(
        self, mock_rerun, auth_client, run_test, test_execution, call_execution
    ):
        mock_rerun.return_value = {"workflow_id": "test-workflow-id", "merged": False}
        _with_attempt_keys(call_execution)
        response = auth_client.post(
            self.URL_TEMPLATE.format(run_test.id),
            {"rerun_type": "eval_only", "test_execution_ids": [str(test_execution.id)]},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        call_execution.refresh_from_db()
        for key, value in _attempt_keys().items():
            assert call_execution.call_metadata[key] == value

    def test_rerun_missing_params(self, auth_client, run_test):
        """Test rerun with neither select_all nor test_execution_ids."""
        url = self.URL_TEMPLATE.format(run_test.id)
        response = auth_client.post(
            url,
            {"rerun_type": "eval_only"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_rerun_invalid_rerun_type(self, auth_client, run_test):
        """Test rerun with invalid rerun_type."""
        url = self.URL_TEMPLATE.format(run_test.id)
        response = auth_client.post(
            url,
            {"rerun_type": "invalid", "select_all": True},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @patch("simulate.temporal.client.rerun_call_executions")
    def test_rerun_rejects_unknown_fields(self, mock_rerun, auth_client, run_test):
        """Unknown request fields should fail before any rerun work starts."""
        url = self.URL_TEMPLATE.format(run_test.id)
        response = auth_client.post(
            url,
            {
                "rerun_type": "eval_only",
                "select_all": True,
                "legacy_extra": "should-not-be-accepted",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["status"] is False
        assert response.data["details"]["legacy_extra"] == ["Unknown field."]
        mock_rerun.assert_not_called()

    def test_rerun_nonexistent_run_test(self, auth_client):
        """Test rerun with non-existent run_test_id returns error."""
        url = self.URL_TEMPLATE.format(uuid.uuid4())
        response = auth_client.post(
            url,
            {"rerun_type": "eval_only", "select_all": True},
            format="json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_rerun_unauthenticated(self, api_client, run_test):
        """Test rerun without authentication."""
        url = self.URL_TEMPLATE.format(run_test.id)
        response = api_client.post(
            url,
            {"rerun_type": "eval_only", "select_all": True},
            format="json",
        )

        # DRF returns 403 Forbidden for unauthenticated requests by default
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    @patch("simulate.temporal.client.rerun_call_executions")
    def test_rerun_skips_test_execution_with_no_calls(
        self,
        mock_rerun,
        auth_client,
        run_test,
        test_execution,
        test_execution_2,
        call_execution_te2,
    ):
        """Test that test executions with no call executions are skipped."""
        mock_rerun.return_value = {"workflow_id": "test-workflow-id", "merged": False}
        # test_execution has no call executions, test_execution_2 has one
        url = self.URL_TEMPLATE.format(run_test.id)
        response = auth_client.post(
            url,
            {"rerun_type": "eval_only", "select_all": True},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["total_test_executions"] == 2

        # Find the skipped result
        skipped = [r for r in data["results"] if r.get("skipped")]
        assert len(skipped) == 1
        assert skipped[0]["test_execution_id"] == str(test_execution.id)

    def test_rerun_no_test_executions_found(self, auth_client, run_test):
        """Test rerun when no test executions match."""
        url = self.URL_TEMPLATE.format(run_test.id)
        response = auth_client.post(
            url,
            {
                "rerun_type": "eval_only",
                "test_execution_ids": [str(uuid.uuid4())],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST


# ============================================================================
# RunTestEvalExplanationSummaryView Tests
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestGetEvalExplanationSummary:
    """Tests for GET /simulate/test-executions/<uuid>/eval-explanation-summary/"""

    URL_TEMPLATE = "/simulate/test-executions/{}/eval-explanation-summary/"

    def test_get_eval_explanation_summary_returns_summary(
        self, auth_client, test_execution
    ):
        """Populated summary is returned with status and last_updated."""
        summary_payload = {
            "total_evals": 3,
            "buckets": [
                {"label": "pass", "count": 2},
                {"label": "fail", "count": 1},
            ],
        }
        last_updated = timezone.now()
        test_execution.eval_explanation_summary = summary_payload
        test_execution.eval_explanation_summary_last_updated = last_updated
        test_execution.eval_explanation_summary_status = (
            EvalExplanationSummaryStatus.COMPLETED
        )
        test_execution.save(
            update_fields=[
                "eval_explanation_summary",
                "eval_explanation_summary_last_updated",
                "eval_explanation_summary_status",
            ]
        )

        url = self.URL_TEMPLATE.format(test_execution.id)
        response = auth_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["status"] is True
        result = body["result"]
        assert result["response"] == summary_payload
        assert result["status"] == EvalExplanationSummaryStatus.COMPLETED
        assert result["last_updated"] is not None

        # Status should not be flipped back to PENDING when summary already exists
        test_execution.refresh_from_db()
        assert (
            test_execution.eval_explanation_summary_status
            == EvalExplanationSummaryStatus.COMPLETED
        )

    def test_get_eval_explanation_summary_unauthenticated_returns_401(
        self, api_client, test_execution
    ):
        """Unauthenticated request is rejected before hitting the view logic."""
        url = self.URL_TEMPLATE.format(test_execution.id)
        response = api_client.get(url)

        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )
        body = response.json()
        assert "detail" in body or body.get("status") is False

    def test_get_eval_explanation_summary_not_found_returns_404(self, auth_client):
        """Unknown test-execution id returns 404 with the standard error body."""
        url = self.URL_TEMPLATE.format(uuid.uuid4())
        response = auth_client.get(url)

        assert response.status_code == status.HTTP_404_NOT_FOUND
        body = response.json()
        assert body.get("status") is False

    def test_get_eval_explanation_summary_other_workspace_returns_404(
        self,
        auth_client,
        organization,
        user,
        agent_definition,
        simulator_agent,
    ):
        """A test-execution scoped to another workspace of the same org is not visible."""
        other_workspace = Workspace.no_workspace_objects.create(
            name="Other EvalSummary Workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        hidden_run_test = RunTest.no_workspace_objects.create(
            name="Hidden Run Test",
            description="Hidden run test in another workspace.",
            agent_definition=agent_definition,
            simulator_agent=simulator_agent,
            organization=organization,
            workspace=other_workspace,
        )
        hidden_summary = {"total_evals": 42, "buckets": []}
        hidden_last_updated = timezone.now()
        hidden_test_execution = TestExecution.no_workspace_objects.create(
            run_test=hidden_run_test,
            status=TestExecution.ExecutionStatus.COMPLETED,
            total_scenarios=1,
            total_calls=1,
            simulator_agent=simulator_agent,
            agent_definition=agent_definition,
            eval_explanation_summary=hidden_summary,
            eval_explanation_summary_last_updated=hidden_last_updated,
            eval_explanation_summary_status=EvalExplanationSummaryStatus.COMPLETED,
        )

        url = self.URL_TEMPLATE.format(hidden_test_execution.id)
        response = auth_client.get(url)

        assert response.status_code == status.HTTP_404_NOT_FOUND
        body = response.json()
        assert body.get("status") is False

        # Target row untouched
        hidden_test_execution.refresh_from_db()
        assert hidden_test_execution.eval_explanation_summary == hidden_summary
        assert (
            hidden_test_execution.eval_explanation_summary_status
            == EvalExplanationSummaryStatus.COMPLETED
        )


@pytest.mark.integration
@pytest.mark.api
class TestTestExecutionRuntimeContracts:
    """Request validation tests for related test-execution actions."""

    def test_column_order_update_accepts_canonical_body(
        self, auth_client, test_execution
    ):
        url = f"/simulate/test-executions/{test_execution.id}/column-order/"
        column_order = [
            {"id": "status", "column_name": "Status", "visible": True},
            {"id": "latency", "column_name": "Latency", "visible": False},
        ]

        response = auth_client.put(
            url,
            {"column_order": column_order},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.data["column_order"] == column_order
        test_execution.refresh_from_db()
        assert test_execution.execution_metadata["column_order"] == column_order

    def test_column_order_update_rejects_unknown_fields(
        self, auth_client, test_execution
    ):
        url = f"/simulate/test-executions/{test_execution.id}/column-order/"
        response = auth_client.put(
            url,
            {
                "column_order": [
                    {"id": "status", "column_name": "Status", "visible": True}
                ],
                "legacy_extra": "should-not-be-accepted",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["status"] is False
        assert response.data["details"]["legacy_extra"] == ["Unknown field."]

    @patch("simulate.views.run_test.TestExecutor")
    def test_cancel_accepts_empty_body(
        self, mock_test_executor, auth_client, test_execution
    ):
        mock_test_executor.return_value.cancel_test.return_value = {
            "success": True,
            "message": "Cancellation initiated",
            "test_execution_id": str(test_execution.id),
        }
        test_execution.status = TestExecution.ExecutionStatus.RUNNING
        test_execution.save(update_fields=["status"])
        url = f"/simulate/test-executions/{test_execution.id}/cancel/"

        response = auth_client.post(url, {}, format="json")

        assert response.status_code == status.HTTP_200_OK
        assert response.data["success"] is True
        test_execution.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.CANCELLING

    def test_cancel_rejects_unknown_fields(self, auth_client, test_execution):
        url = f"/simulate/test-executions/{test_execution.id}/cancel/"
        response = auth_client.post(
            url,
            {"legacy_extra": "should-not-be-accepted"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["status"] is False
        assert response.data["details"]["legacy_extra"] == ["Unknown field."]

    def test_cancel_other_workspace_returns_404(
        self,
        auth_client,
        organization,
        user,
        agent_definition,
        simulator_agent,
    ):
        other_workspace = Workspace.no_workspace_objects.create(
            name="Other Cancel Workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        hidden_run_test = RunTest.no_workspace_objects.create(
            name="Hidden Cancel Run Test",
            description="Run test in another workspace",
            agent_definition=agent_definition,
            simulator_agent=simulator_agent,
            organization=organization,
            workspace=other_workspace,
        )
        hidden_te = TestExecution.no_workspace_objects.create(
            run_test=hidden_run_test,
            status=TestExecution.ExecutionStatus.RUNNING,
            total_scenarios=1,
            total_calls=1,
            simulator_agent=simulator_agent,
            agent_definition=agent_definition,
        )
        url = f"/simulate/test-executions/{hidden_te.id}/cancel/"
        response = auth_client.post(url, {}, format="json")

        assert response.status_code == status.HTTP_404_NOT_FOUND
        hidden_te.refresh_from_db()
        assert hidden_te.status == TestExecution.ExecutionStatus.RUNNING

    @staticmethod
    def _hosted_job_for(test_execution, state):
        """The hosted harness job that ran this execution's calls."""
        run_test = test_execution.run_test
        return HostedHarnessJob.no_workspace_objects.create(
            organization=run_test.organization,
            workspace=run_test.workspace,
            run_id=uuid.uuid4(),
            idempotency_key=f"cancel-{uuid.uuid4()}",
            request_digest=f"sha256:{'0' * 64}",
            schema_version="1.4",
            payload={},
            state=state,
            seed=1,
            scenario_count=1,
            artifact_level="standard",
            max_artifact_bytes=1,
            deadline_at=timezone.now() + timedelta(hours=1),
            run_test=run_test,
            test_execution=test_execution,
        )

    @pytest.mark.parametrize(
        "job_state",
        [
            HostedHarnessJob.State.COMPLETED,
            HostedHarnessJob.State.FAILED,
            HostedHarnessJob.State.CANCELED,
        ],
    )
    @patch("simulate.views.run_test.TestExecutor")
    def test_cancel_refuses_to_stop_grading_on_a_finished_harness_run(
        self, mock_test_executor, job_state, auth_client, test_execution
    ):
        job = self._hosted_job_for(test_execution, job_state)
        test_execution.status = TestExecution.ExecutionStatus.EVALUATING
        test_execution.save(update_fields=["status"])

        response = auth_client.post(
            f"/simulate/test-executions/{test_execution.id}/cancel/",
            {},
            format="json",
        )

        assert response.status_code == status.HTTP_409_CONFLICT
        assert response.data["message"] == (
            "Grading can't be stopped. It finishes on its own."
        )
        mock_test_executor.assert_not_called()
        test_execution.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.EVALUATING
        job.refresh_from_db()
        assert job.state == job_state
        assert job.cancel_requested_at is None

    @patch("simulate.views.run_test.TestExecutor")
    def test_cancel_refuses_grading_on_a_harness_run_whose_execution_has_no_job(
        self, mock_test_executor, auth_client, test_execution
    ):
        """A run of a harness environment is graded again as a harness run
        whether or not its own execution has a job, so it is refused a stop
        by the same test."""
        self._owned_by_a_harness_environment(test_execution.run_test)
        test_execution.status = TestExecution.ExecutionStatus.EVALUATING
        test_execution.save(update_fields=["status"])

        response = auth_client.post(
            f"/simulate/test-executions/{test_execution.id}/cancel/",
            {},
            format="json",
        )

        assert response.status_code == status.HTTP_409_CONFLICT
        mock_test_executor.assert_not_called()
        test_execution.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.EVALUATING

    @patch("simulate.views.run_test.TestExecutor")
    def test_cancel_stops_a_running_hosted_harness_run(
        self, mock_test_executor, auth_client, test_execution
    ):
        mock_test_executor.return_value.cancel_test.return_value = {
            "success": True,
            "message": "Cancellation initiated",
            "test_execution_id": str(test_execution.id),
        }
        self._hosted_job_for(test_execution, HostedHarnessJob.State.RUNNING)
        test_execution.status = TestExecution.ExecutionStatus.RUNNING
        test_execution.save(update_fields=["status"])

        response = auth_client.post(
            f"/simulate/test-executions/{test_execution.id}/cancel/",
            {},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        mock_test_executor.return_value.cancel_test.assert_called_once()
        test_execution.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.CANCELLING

    @patch("simulate.views.run_test.TestExecutor")
    def test_cancel_stops_grading_on_a_run_with_no_hosted_job(
        self, mock_test_executor, auth_client, test_execution
    ):
        mock_test_executor.return_value.cancel_test.return_value = {
            "success": True,
            "message": "Cancellation initiated",
            "test_execution_id": str(test_execution.id),
        }
        test_execution.status = TestExecution.ExecutionStatus.EVALUATING
        test_execution.save(update_fields=["status"])

        response = auth_client.post(
            f"/simulate/test-executions/{test_execution.id}/cancel/",
            {},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        mock_test_executor.return_value.cancel_test.assert_called_once()
        test_execution.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.CANCELLING

    @pytest.mark.parametrize(
        "finished",
        [
            TestExecution.ExecutionStatus.COMPLETED,
            TestExecution.ExecutionStatus.FAILED,
            TestExecution.ExecutionStatus.CANCELLED,
        ],
    )
    @patch("simulate.views.run_test.TestExecutor")
    def test_stopping_a_finished_run_keeps_its_outcome(
        self, mock_test_executor, finished, auth_client, test_execution
    ):
        completed_at = timezone.now() - timedelta(hours=1)
        test_execution.status = finished
        test_execution.completed_at = completed_at
        test_execution.save(update_fields=["status", "completed_at"])

        response = auth_client.post(
            f"/simulate/test-executions/{test_execution.id}/cancel/",
            {},
            format="json",
        )

        assert response.status_code == status.HTTP_409_CONFLICT
        assert response.data["message"] == "This run has already finished."
        mock_test_executor.assert_not_called()
        test_execution.refresh_from_db()
        assert test_execution.status == finished
        assert test_execution.completed_at == completed_at

    def test_a_run_that_finishes_while_it_is_stopped_keeps_its_outcome(
        self, test_execution
    ):
        """The stop was accepted, then the run completed before the stop's
        final write: the completed outcome and its time stay."""
        from simulate.services.test_executor import TestExecutor

        completed_at = timezone.now() - timedelta(minutes=1)
        test_execution.status = TestExecution.ExecutionStatus.COMPLETED
        test_execution.completed_at = completed_at
        test_execution.save(update_fields=["status", "completed_at"])

        result = TestExecutor(initialize_voice_service=False).cancel_test(
            test_execution_id=str(test_execution.id)
        )

        assert result["success"] is True
        test_execution.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.COMPLETED
        assert test_execution.completed_at == completed_at

    def test_stopping_a_running_run_ends_it_cancelled(self, test_execution):
        from simulate.services.test_executor import TestExecutor

        test_execution.status = TestExecution.ExecutionStatus.CANCELLING
        test_execution.completed_at = None
        test_execution.picked_up_by_executor = True
        test_execution.save(
            update_fields=["status", "completed_at", "picked_up_by_executor"]
        )

        result = TestExecutor(initialize_voice_service=False).cancel_test(
            test_execution_id=str(test_execution.id)
        )

        assert result["success"] is True
        test_execution.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.CANCELLED
        assert test_execution.completed_at is not None
        assert test_execution.picked_up_by_executor is False

    def test_eval_summary_refresh_rejects_unknown_fields(
        self, auth_client, test_execution
    ):
        url = (
            f"/simulate/test-executions/{test_execution.id}/"
            "eval-explanation-summary/refresh/"
        )
        response = auth_client.post(
            url,
            {"legacy_extra": "should-not-be-accepted"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["status"] is False
        assert response.data["details"]["legacy_extra"] == ["Unknown field."]

    @patch(
        "simulate.views.run_test.run_eval_summary_task.apply_async",
        side_effect=TimeoutError("temporal dispatch timed out"),
    )
    def test_eval_summary_refresh_that_cannot_queue_says_so(
        self, mock_apply_async, auth_client, test_execution
    ):
        url = (
            f"/simulate/test-executions/{test_execution.id}/"
            "eval-explanation-summary/refresh/"
        )

        response = auth_client.post(url, {}, format="json")

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        mock_apply_async.assert_called_once()
        # The run, and the press's stamp the job claims by.
        handed_id, handed_stamp = mock_apply_async.call_args.kwargs["args"]
        assert handed_id == str(test_execution.id)
        assert parse_datetime(handed_stamp) is not None
        test_execution.refresh_from_db()
        assert (
            test_execution.eval_explanation_summary_status
            == EvalExplanationSummaryStatus.PENDING
        )

    def test_optimiser_refresh_rejects_unknown_fields(
        self, auth_client, test_execution
    ):
        url = (
            f"/simulate/test-executions/{test_execution.id}/optimiser-analysis/refresh/"
        )
        response = auth_client.post(
            url,
            {"legacy_extra": "should-not-be-accepted"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["status"] is False
        assert response.data["details"]["legacy_extra"] == ["Unknown field."]

    def test_run_new_evals_rejects_unknown_fields(self, auth_client, run_test):
        url = f"/simulate/run-tests/{run_test.id}/run-new-evals/"
        response = auth_client.post(
            url,
            {
                "select_all": True,
                "eval_config_ids": [],
                "legacy_extra": "should-not-be-accepted",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["status"] is False
        assert response.data["details"]["legacy_extra"] == ["Unknown field."]

    @pytest.mark.parametrize(
        "eval_completed_before",
        [True, False, None],
        ids=["finished", "not-finished", "never-set"],
    )
    @patch(
        "simulate.views.run_test.run_new_evals_on_call_executions_task.apply_async",
        side_effect=TimeoutError("temporal dispatch timed out"),
    )
    def test_run_new_evals_tolerates_dispatch_failure(
        self,
        mock_apply_async,
        eval_completed_before,
        auth_client,
        run_test,
        test_execution,
        call_execution,
        organization,
    ):
        eval_template = EvalTemplate.objects.create(
            name="dispatch failure eval",
            config={"output": "Pass/Fail"},
            organization=organization,
        )
        eval_config = SimulateEvalConfig.objects.create(
            name="dispatch failure config",
            eval_template=eval_template,
            run_test=run_test,
            config={},
            mapping={},
        )
        # A suite eval the harness already scored on this call: a failed
        # dispatch must not leave its score replaced by a pending placeholder.
        suite_template = EvalTemplate.objects.create(
            name="dispatch failure suite eval",
            config={"required_keys": ["conversation"], "output": "Pass/Fail"},
            owner="system",
        )
        suite_config = SimulateEvalConfig.objects.create(
            name="Task completion",
            eval_template=suite_template,
            run_test=run_test,
            config={},
            mapping={},
        )
        call_execution.eval_outputs[str(suite_config.id)] = {
            "name": "Task completion",
            "output": "Passed",
            "output_type": "Pass/Fail",
            "reason": "The agent finished the task.",
            "status": "completed",
            "source": "harness",
        }
        call_execution.call_metadata = {"eval_started": True}
        if eval_completed_before is not None:
            call_execution.call_metadata["eval_completed"] = eval_completed_before
        call_execution.save(update_fields=["eval_outputs", "call_metadata"])
        outputs_before = dict(call_execution.eval_outputs)
        url = f"/simulate/run-tests/{run_test.id}/run-new-evals/"

        response = auth_client.post(
            url,
            {
                "test_execution_ids": [str(test_execution.id)],
                "eval_config_ids": [str(eval_config.id), str(suite_config.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert "may not have started" in response.data["message"]
        assert response.data["dispatched"] is False
        assert response.data["call_execution_count"] == 1
        mock_apply_async.assert_called_once()

        call_execution.refresh_from_db()
        test_execution.refresh_from_db()
        # Every call is back to what it held: the harness score is untouched
        # and the eval that was never graded has no placeholder left behind.
        assert call_execution.eval_outputs == outputs_before
        assert test_execution.status == TestExecution.ExecutionStatus.COMPLETED
        assert test_execution.picked_up_by_executor is False
        assert (
            test_execution.execution_metadata["eval_dispatch_failed"]
            == "temporal dispatch timed out"
        )
        assert call_execution.call_metadata["eval_started"] is False
        assert (
            call_execution.call_metadata["eval_dispatch_failed"]
            == "temporal dispatch timed out"
        )
        assert call_execution.call_metadata.get("eval_completed") == (
            eval_completed_before
        )
        assert ("eval_completed" in call_execution.call_metadata) is (
            eval_completed_before is not None
        )

        # Adding an eval to the run afterwards sees each call exactly as it
        # was before the failed dispatch.
        added_template = EvalTemplate.objects.create(
            name="added after a failed dispatch",
            config={"required_keys": ["output"], "output": "Pass/Fail"},
            organization=organization,
        )
        added = SimulateEvalConfig.objects.create(
            name="Added after a failed dispatch",
            eval_template=added_template,
            run_test=run_test,
            config={},
            mapping={"output": "transcript"},
        )
        counts = queue_eval_for_finished_calls(
            test_execution, added, keep_replaced=True
        )
        assert counts["queued"] == (1 if eval_completed_before else 0)
        assert counts["skipped_pending"] == (0 if eval_completed_before else 1)

    @staticmethod
    def _owned_by_a_harness_environment(run_test):
        """Link the run test to a harness job, as registering an environment's
        scenarios does; only then is it a harness run."""
        HostedHarnessJob.no_workspace_objects.create(
            organization=run_test.organization,
            workspace=run_test.workspace,
            run_id=uuid.uuid4(),
            idempotency_key=f"regrade-{uuid.uuid4()}",
            request_digest=f"sha256:{'0' * 64}",
            schema_version="1.4",
            payload={},
            state=HostedHarnessJob.State.COMPLETED,
            seed=1,
            scenario_count=1,
            artifact_level="standard",
            max_artifact_bytes=1,
            deadline_at=timezone.now() + timedelta(hours=1),
            run_test=run_test,
        )

    @pytest.mark.parametrize(
        ("owner", "required_keys"),
        [
            ("user", ["conversation"]),
            ("system", ["conversation", "expected_response"]),
            ("system", []),
        ],
        ids=["per-scenario-claim", "asks-for-more", "asks-for-nothing"],
    )
    @patch("simulate.views.run_test.run_new_evals_on_call_executions_task.apply_async")
    def test_run_new_evals_refuses_a_harness_only_eval_before_writing_anything(
        self,
        mock_apply_async,
        owner,
        required_keys,
        auth_client,
        run_test,
        test_execution,
        call_execution,
        organization,
    ):
        self._owned_by_a_harness_environment(run_test)
        harness_template = EvalTemplate.objects.create(
            name="harness_only_eval",
            config={"required_keys": required_keys, "output": "Pass/Fail"},
            owner=owner,
            organization=organization,
        )
        harness = SimulateEvalConfig.objects.create(
            name="Harness claim",
            eval_template=harness_template,
            run_test=run_test,
            config={},
            mapping={},
        )
        mapped_template = EvalTemplate.objects.create(
            name="mapped_regrade_eval",
            config={"required_keys": ["output"], "output": "Pass/Fail"},
            organization=organization,
        )
        mapped = SimulateEvalConfig.objects.create(
            name="Mapped",
            eval_template=mapped_template,
            run_test=run_test,
            config={},
            mapping={"output": "transcript"},
        )
        outputs_before = dict(call_execution.eval_outputs)
        metadata_before = dict(test_execution.execution_metadata or {})

        response = auth_client.post(
            f"/simulate/run-tests/{run_test.id}/run-new-evals/",
            {
                "test_execution_ids": [str(test_execution.id)],
                "eval_config_ids": [str(mapped.id), str(harness.id)],
                "enable_tool_evaluation": True,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["message"] == (
            "Harness claim is scored by the harness during the call. "
            "Only rerunning the call refreshes it."
        )
        mock_apply_async.assert_not_called()

        test_execution.refresh_from_db()
        call_execution.refresh_from_db()
        run_test.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.COMPLETED
        assert (test_execution.execution_metadata or {}) == metadata_before
        assert call_execution.eval_outputs == outputs_before
        assert run_test.enable_tool_evaluation is False

    @pytest.mark.parametrize(
        ("owner", "required_keys"),
        [
            ("user", ["conversation"]),
            ("system", ["conversation", "agent_prompt"]),
            ("system", []),
        ],
        ids=["claim-shaped", "suite-shaped", "asks-for-nothing"],
    )
    @patch("simulate.views.run_test.run_new_evals_on_call_executions_task.apply_async")
    def test_run_new_evals_grades_every_eval_on_a_run_no_harness_owns_as_before(
        self,
        mock_apply_async,
        owner,
        required_keys,
        auth_client,
        run_test,
        test_execution,
        call_execution,
        organization,
    ):
        template = EvalTemplate.objects.create(
            name="native_empty_mapping_eval",
            config={"required_keys": required_keys, "output": "Pass/Fail"},
            owner=owner,
            organization=organization,
        )
        cfg = SimulateEvalConfig.objects.create(
            name="Native empty mapping",
            eval_template=template,
            run_test=run_test,
            config={},
            mapping={},
        )

        response = auth_client.post(
            f"/simulate/run-tests/{run_test.id}/run-new-evals/",
            {
                "test_execution_ids": [str(test_execution.id)],
                "eval_config_ids": [str(cfg.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.data["dispatched"] is True
        mock_apply_async.assert_called_once_with(
            args=([str(call_execution.id)], [str(cfg.id)])
        )

        cfg.refresh_from_db()
        call_execution.refresh_from_db()
        test_execution.refresh_from_db()
        assert cfg.mapping == {}
        assert call_execution.eval_outputs[str(cfg.id)] == {"status": "pending"}
        assert test_execution.status == TestExecution.ExecutionStatus.EVALUATING

    @pytest.mark.parametrize(
        "required_keys",
        [["conversation"], ["conversation", "agent_prompt"]],
    )
    @patch("simulate.views.run_test.run_new_evals_on_call_executions_task.apply_async")
    def test_run_new_evals_sends_a_suite_eval_by_id_alone(
        self,
        mock_apply_async,
        required_keys,
        auth_client,
        run_test,
        test_execution,
        call_execution,
    ):
        self._owned_by_a_harness_environment(run_test)
        template = EvalTemplate.objects.create(
            name="suite_regrade_eval",
            config={"required_keys": required_keys, "output": "Pass/Fail"},
            owner="system",
        )
        cfg = SimulateEvalConfig.objects.create(
            name="Task completion",
            eval_template=template,
            run_test=run_test,
            config={},
            mapping={},
        )

        response = auth_client.post(
            f"/simulate/run-tests/{run_test.id}/run-new-evals/",
            {
                "test_execution_ids": [str(test_execution.id)],
                "eval_config_ids": [str(cfg.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.data["dispatched"] is True
        # The grader works out the suite eval's inputs itself, so nothing but
        # ids crosses to a worker that may be older than this server.
        mock_apply_async.assert_called_once_with(
            args=([str(call_execution.id)], [str(cfg.id)])
        )

        cfg.refresh_from_db()
        call_execution.refresh_from_db()
        test_execution.refresh_from_db()
        assert cfg.mapping == {}
        assert call_execution.eval_outputs[str(cfg.id)] == {"status": "pending"}
        assert test_execution.status == TestExecution.ExecutionStatus.EVALUATING

    @patch("simulate.views.run_test.run_new_evals_on_call_executions_task.apply_async")
    def test_run_new_evals_on_a_harness_run_saves_enable_tool_evaluation(
        self,
        mock_apply_async,
        auth_client,
        run_test,
        test_execution,
        call_execution,
    ):
        self._owned_by_a_harness_environment(run_test)
        template = EvalTemplate.objects.create(
            name="suite_tool_eval_toggle",
            config={"required_keys": ["conversation"], "output": "Pass/Fail"},
            owner="system",
        )
        cfg = SimulateEvalConfig.objects.create(
            name="Task completion",
            eval_template=template,
            run_test=run_test,
            config={},
            mapping={},
        )
        assert run_test.enable_tool_evaluation is False

        response = auth_client.post(
            f"/simulate/run-tests/{run_test.id}/run-new-evals/",
            {
                "test_execution_ids": [str(test_execution.id)],
                "eval_config_ids": [str(cfg.id)],
                "enable_tool_evaluation": True,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        mock_apply_async.assert_called_once()
        run_test.refresh_from_db()
        assert run_test.enable_tool_evaluation is True

    @pytest.mark.parametrize(
        "job_state",
        [
            HostedHarnessJob.State.RUNNING,
            HostedHarnessJob.State.FINALIZING,
            HostedHarnessJob.State.CLEANING_UP,
            HostedHarnessJob.State.RETRY_WAIT,
        ],
    )
    @patch("simulate.views.run_test.run_new_evals_on_call_executions_task.apply_async")
    def test_run_new_evals_refuses_a_harness_run_whose_job_is_still_finishing(
        self,
        mock_apply_async,
        job_state,
        auth_client,
        run_test,
        test_execution,
        call_execution,
    ):
        """The calls can all be ingested, making the run COMPLETED, while the
        job is still tearing its sandbox down and has yet to write its end
        state onto the run."""
        self._hosted_job_for(test_execution, job_state)
        template = EvalTemplate.objects.create(
            name="suite_eval_job_still_live",
            config={"required_keys": ["conversation"], "output": "Pass/Fail"},
            owner="system",
        )
        cfg = SimulateEvalConfig.objects.create(
            name="Task completion",
            eval_template=template,
            run_test=run_test,
            config={},
            mapping={},
        )
        call_execution.eval_outputs = {
            **call_execution.eval_outputs,
            str(cfg.id): {"source": "harness", "output": "Passed"},
        }
        call_execution.save(update_fields=["eval_outputs"])
        outputs_before = dict(call_execution.eval_outputs)
        assert test_execution.status == TestExecution.ExecutionStatus.COMPLETED
        assert run_test.enable_tool_evaluation is False

        response = auth_client.post(
            f"/simulate/run-tests/{run_test.id}/run-new-evals/",
            {
                "test_execution_ids": [str(test_execution.id)],
                "eval_config_ids": [str(cfg.id)],
                "enable_tool_evaluation": True,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_409_CONFLICT
        assert response.data["message"] == (
            "This run is still finishing. Try again in a moment."
        )
        mock_apply_async.assert_not_called()

        test_execution.refresh_from_db()
        call_execution.refresh_from_db()
        run_test.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.COMPLETED
        assert call_execution.eval_outputs == outputs_before
        assert run_test.enable_tool_evaluation is False

    @pytest.mark.parametrize(
        "execution_status",
        [
            TestExecution.ExecutionStatus.COMPLETED,
            TestExecution.ExecutionStatus.RUNNING,
        ],
        ids=["over-the-harness-only-refusal", "over-the-not-completed-refusal"],
    )
    @patch("simulate.views.run_test.run_new_evals_on_call_executions_task.apply_async")
    def test_run_new_evals_says_still_finishing_before_any_other_refusal(
        self,
        mock_apply_async,
        execution_status,
        auth_client,
        run_test,
        test_execution,
        call_execution,
        organization,
    ):
        self._hosted_job_for(test_execution, HostedHarnessJob.State.CLEANING_UP)
        test_execution.status = execution_status
        test_execution.save(update_fields=["status"])
        template = EvalTemplate.objects.create(
            name="harness_claim_while_job_live",
            config={"required_keys": ["conversation"], "output": "Pass/Fail"},
            owner="user",
            organization=organization,
        )
        harness_only = SimulateEvalConfig.objects.create(
            name="Harness claim",
            eval_template=template,
            run_test=run_test,
            config={},
            mapping={},
        )

        response = auth_client.post(
            f"/simulate/run-tests/{run_test.id}/run-new-evals/",
            {
                "test_execution_ids": [str(test_execution.id)],
                "eval_config_ids": [str(harness_only.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_409_CONFLICT
        assert response.data["message"] == (
            "This run is still finishing. Try again in a moment."
        )
        mock_apply_async.assert_not_called()
        test_execution.refresh_from_db()
        assert test_execution.status == execution_status

    @pytest.mark.parametrize(
        "job_state",
        [
            HostedHarnessJob.State.COMPLETED,
            HostedHarnessJob.State.FAILED,
            HostedHarnessJob.State.CANCELED,
        ],
    )
    @patch("simulate.views.run_test.run_new_evals_on_call_executions_task.apply_async")
    def test_run_new_evals_regrades_a_harness_run_whose_job_has_ended(
        self,
        mock_apply_async,
        job_state,
        auth_client,
        run_test,
        test_execution,
        call_execution,
    ):
        self._hosted_job_for(test_execution, job_state)
        template = EvalTemplate.objects.create(
            name="suite_eval_job_ended",
            config={"required_keys": ["conversation"], "output": "Pass/Fail"},
            owner="system",
        )
        cfg = SimulateEvalConfig.objects.create(
            name="Task completion",
            eval_template=template,
            run_test=run_test,
            config={},
            mapping={},
        )

        response = auth_client.post(
            f"/simulate/run-tests/{run_test.id}/run-new-evals/",
            {
                "test_execution_ids": [str(test_execution.id)],
                "eval_config_ids": [str(cfg.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        mock_apply_async.assert_called_once_with(
            args=([str(call_execution.id)], [str(cfg.id)])
        )
        test_execution.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.EVALUATING

    @patch("simulate.views.run_test.run_new_evals_on_call_executions_task.apply_async")
    def test_run_new_evals_sees_the_status_teardown_wrote_with_the_job_end(
        self,
        mock_apply_async,
        auth_client,
        run_test,
        test_execution,
        call_execution,
    ):
        """Teardown commits the job's end state and the run's status together,
        so a job that reads as ended must be followed by a status read that
        sees the run's new status."""
        self._hosted_job_for(test_execution, HostedHarnessJob.State.FAILED)
        template = EvalTemplate.objects.create(
            name="suite_eval_teardown_race",
            config={"required_keys": ["conversation"], "output": "Pass/Fail"},
            owner="system",
        )
        cfg = SimulateEvalConfig.objects.create(
            name="Task completion",
            eval_template=template,
            run_test=run_test,
            config={},
            mapping={},
        )
        jobs = HostedHarnessJob.no_workspace_objects
        real_filter = jobs.filter

        def teardown_commits_during_the_job_read():
            TestExecution.objects.filter(id=test_execution.id).update(
                status=TestExecution.ExecutionStatus.FAILED
            )
            return False

        def job_filter(*args, **kwargs):
            if "test_execution__in" not in kwargs:
                return real_filter(*args, **kwargs)
            job_read = MagicMock()
            job_read.exclude.return_value.exists.side_effect = (
                teardown_commits_during_the_job_read
            )
            return job_read

        with patch.object(jobs, "filter", side_effect=job_filter):
            response = auth_client.post(
                f"/simulate/run-tests/{run_test.id}/run-new-evals/",
                {
                    "test_execution_ids": [str(test_execution.id)],
                    "eval_config_ids": [str(cfg.id)],
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        mock_apply_async.assert_not_called()
        test_execution.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.FAILED

    @patch("simulate.views.run_test.run_new_evals_on_call_executions_task.apply_async")
    def test_run_new_evals_keeps_the_old_dispatch_shape_for_mapped_evals(
        self,
        mock_apply_async,
        auth_client,
        run_test,
        test_execution,
        call_execution,
        organization,
    ):
        self._owned_by_a_harness_environment(run_test)
        template = EvalTemplate.objects.create(
            name="mapped_shape_eval",
            config={"required_keys": ["output"], "output": "Pass/Fail"},
            organization=organization,
        )
        cfg = SimulateEvalConfig.objects.create(
            name="Mapped shape",
            eval_template=template,
            run_test=run_test,
            config={},
            mapping={"output": "transcript"},
        )

        response = auth_client.post(
            f"/simulate/run-tests/{run_test.id}/run-new-evals/",
            {
                "test_execution_ids": [str(test_execution.id)],
                "eval_config_ids": [str(cfg.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        mock_apply_async.assert_called_once_with(
            args=([str(call_execution.id)], [str(cfg.id)])
        )

    @staticmethod
    def _mapped_config(run_test, organization, name="Mapped regrade"):
        template = EvalTemplate.objects.create(
            name=f"{name} template",
            config={"required_keys": ["output"], "output": "Pass/Fail"},
            organization=organization,
        )
        return SimulateEvalConfig.objects.create(
            name=name,
            eval_template=template,
            run_test=run_test,
            config={},
            mapping={"output": "transcript"},
        )

    @staticmethod
    def _post_run_new_evals(client, run_test, executions, configs, **extra):
        return client.post(
            f"/simulate/run-tests/{run_test.id}/run-new-evals/",
            {
                "test_execution_ids": [str(execution.id) for execution in executions],
                "eval_config_ids": [str(config.id) for config in configs],
                **extra,
            },
            format="json",
        )

    @patch("simulate.views.run_test.run_new_evals_on_call_executions_task.apply_async")
    def test_run_new_evals_refuses_a_run_with_no_calls_before_writing_anything(
        self,
        mock_apply_async,
        auth_client,
        run_test,
        test_execution,
        organization,
    ):
        cfg = self._mapped_config(run_test, organization)
        metadata_before = dict(test_execution.execution_metadata or {})

        response = self._post_run_new_evals(
            auth_client,
            run_test,
            [test_execution],
            [cfg],
            enable_tool_evaluation=True,
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["message"] == (
            "No call executions found in the selected test executions."
        )
        mock_apply_async.assert_not_called()
        test_execution.refresh_from_db()
        run_test.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.COMPLETED
        assert (test_execution.execution_metadata or {}) == metadata_before
        assert run_test.enable_tool_evaluation is False

    @pytest.mark.parametrize(
        ("call_statuses", "graded"),
        [
            ([CallExecution.CallStatus.FAILED], False),
            (
                [CallExecution.CallStatus.FAILED, CallExecution.CallStatus.CANCELLED],
                False,
            ),
            (
                [CallExecution.CallStatus.FAILED, CallExecution.CallStatus.COMPLETED],
                True,
            ),
        ],
        ids=["all-failed", "failed-and-cancelled", "one-completed"],
    )
    @patch("simulate.views.run_test.run_new_evals_on_call_executions_task.apply_async")
    def test_run_new_evals_refuses_a_run_whose_calls_never_completed(
        self,
        mock_apply_async,
        call_statuses,
        graded,
        auth_client,
        run_test,
        test_execution,
        scenario,
        organization,
    ):
        """The graders skip every call that did not complete, and a run leaves
        EVALUATING only once a completed call has been graded; one completed
        call is enough."""
        calls = [
            CallExecution.objects.create(
                test_execution=test_execution,
                scenario=scenario,
                phone_number="+1234567890",
                status=call_status,
                eval_outputs={"eval1": {"score": 0.9}},
            )
            for call_status in call_statuses
        ]
        cfg = self._mapped_config(run_test, organization)

        response = self._post_run_new_evals(
            auth_client, run_test, [test_execution], [cfg]
        )

        test_execution.refresh_from_db()
        if graded:
            assert response.status_code == status.HTTP_200_OK, response.data
            mock_apply_async.assert_called_once()
            assert test_execution.status == TestExecution.ExecutionStatus.EVALUATING
            return
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["message"] == (
            "Nothing to grade again: no call in this run completed."
        )
        mock_apply_async.assert_not_called()
        assert test_execution.status == TestExecution.ExecutionStatus.COMPLETED
        for call in calls:
            call.refresh_from_db()
            assert call.eval_outputs == {"eval1": {"score": 0.9}}

    @pytest.mark.parametrize(
        ("failed_runs", "message_start"),
        [
            (1, "1 of the 2 selected runs has no completed call: "),
            (3, "3 of the 4 selected runs have no completed call: "),
            (4, "4 of the 5 selected runs have no completed call: "),
        ],
        ids=["one", "all-shown", "more-than-shown"],
    )
    @patch("simulate.views.run_test.run_new_evals_on_call_executions_task.apply_async")
    def test_run_new_evals_refuses_a_selection_with_one_run_that_has_no_completed_call(
        self,
        mock_apply_async,
        failed_runs,
        message_start,
        auth_client,
        run_test,
        test_execution,
        call_execution,
        scenario,
        organization,
    ):
        """Grading the other runs would still leave these in EVALUATING, and
        the refusal names which of the selected runs they are."""
        failed = []
        for _ in range(failed_runs):
            failed_run = TestExecution.objects.create(
                run_test=run_test,
                status=TestExecution.ExecutionStatus.COMPLETED,
                total_scenarios=1,
                total_calls=1,
            )
            CallExecution.objects.create(
                test_execution=failed_run,
                scenario=scenario,
                phone_number="+1234567890",
                status=CallExecution.CallStatus.FAILED,
            )
            failed.append(failed_run)
        cfg = self._mapped_config(run_test, organization)

        response = self._post_run_new_evals(
            auth_client, run_test, [test_execution, *failed], [cfg]
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        message = response.data["message"]
        assert message.startswith(message_start) and message.endswith(".")
        listed = message[len(message_start) : -1].split(", ")
        if failed_runs > 3:
            assert listed.pop() == "..."
        assert len(listed) == min(failed_runs, 3)
        assert set(listed) <= {str(run.id) for run in failed}
        mock_apply_async.assert_not_called()
        for execution in (test_execution, *failed):
            execution.refresh_from_db()
            assert execution.status == TestExecution.ExecutionStatus.COMPLETED

    @pytest.mark.parametrize(
        "raced", ["the-only-run", "one-of-two-runs"], ids=lambda raced: raced
    )
    @patch("simulate.views.run_test.run_new_evals_on_call_executions_task.apply_async")
    def test_run_new_evals_refuses_a_second_request_that_raced_the_first(
        self,
        mock_apply_async,
        raced,
        auth_client,
        run_test,
        test_execution,
        call_execution,
        scenario,
        organization,
    ):
        """Both requests read COMPLETED; the first moves the run to EVALUATING
        before the second writes. The second claims nothing, writes nothing,
        and dispatches nothing."""
        executions = [test_execution]
        if raced == "one-of-two-runs":
            other = TestExecution.objects.create(
                run_test=run_test,
                status=TestExecution.ExecutionStatus.COMPLETED,
                total_scenarios=1,
                total_calls=1,
            )
            CallExecution.objects.create(
                test_execution=other,
                scenario=scenario,
                phone_number="+1234567890",
                status=CallExecution.CallStatus.COMPLETED,
            )
            executions.append(other)
        cfg = self._mapped_config(run_test, organization)
        outputs_before = dict(call_execution.eval_outputs)
        metadata_before = dict(test_execution.execution_metadata or {})
        # The last read before the claim is the completed-call check; the
        # first request's claim lands right after it.
        manager = CallExecution.objects
        real_filter = manager.filter

        def first_request_claims_in_between(*args, **kwargs):
            if kwargs.get("status") == CallExecution.CallStatus.COMPLETED:
                TestExecution.objects.filter(id=test_execution.id).update(
                    status=TestExecution.ExecutionStatus.EVALUATING
                )
            return real_filter(*args, **kwargs)

        with patch.object(
            manager, "filter", side_effect=first_request_claims_in_between
        ):
            response = self._post_run_new_evals(
                auth_client,
                run_test,
                executions,
                [cfg],
                enable_tool_evaluation=True,
            )

        assert response.status_code == status.HTTP_409_CONFLICT
        assert response.data["message"] == "Grading is already running on this run."
        mock_apply_async.assert_not_called()
        test_execution.refresh_from_db()
        call_execution.refresh_from_db()
        run_test.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.EVALUATING
        assert (test_execution.execution_metadata or {}) == metadata_before
        assert call_execution.eval_outputs == outputs_before
        assert run_test.enable_tool_evaluation is False
        for execution in executions[1:]:
            execution.refresh_from_db()
            assert execution.status == TestExecution.ExecutionStatus.COMPLETED

    def _suite_eval_on_a_finished_harness_run(self, run_test, test_execution):
        self._hosted_job_for(test_execution, HostedHarnessJob.State.COMPLETED)
        template = EvalTemplate.objects.create(
            name=f"suite_eval_{uuid.uuid4().hex[:6]}",
            config={"required_keys": ["conversation"], "output": "Pass/Fail"},
            owner="system",
        )
        return SimulateEvalConfig.objects.create(
            name="Task completion",
            eval_template=template,
            run_test=run_test,
            config={},
            mapping={},
        )

    @pytest.mark.parametrize(
        "failing_write",
        [CallExecution, TestExecution],
        ids=["placeholders", "column-order"],
    )
    @patch("simulate.views.run_test.run_new_evals_on_call_executions_task.apply_async")
    def test_run_new_evals_leaves_the_run_as_it_was_when_a_write_after_the_claim_fails(
        self,
        mock_apply_async,
        failing_write,
        auth_client,
        run_test,
        test_execution,
        call_execution,
    ):
        cfg = self._suite_eval_on_a_finished_harness_run(run_test, test_execution)
        outputs_before = dict(call_execution.eval_outputs)
        call_metadata_before = dict(call_execution.call_metadata or {})
        metadata_before = dict(test_execution.execution_metadata or {})

        with patch.object(
            failing_write.objects,
            "bulk_update",
            side_effect=OperationalError("statement timeout"),
        ):
            response = self._post_run_new_evals(
                auth_client,
                run_test,
                [test_execution],
                [cfg],
                enable_tool_evaluation=True,
            )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        mock_apply_async.assert_not_called()
        test_execution.refresh_from_db()
        call_execution.refresh_from_db()
        run_test.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.COMPLETED
        assert (test_execution.execution_metadata or {}) == metadata_before
        assert call_execution.eval_outputs == outputs_before
        assert (call_execution.call_metadata or {}) == call_metadata_before
        assert run_test.enable_tool_evaluation is False

    @patch("simulate.views.run_test.run_new_evals_on_call_executions_task.apply_async")
    def test_run_new_evals_on_every_run_leaves_out_a_run_started_meanwhile(
        self,
        mock_apply_async,
        auth_client,
        run_test,
        test_execution,
        call_execution,
        scenario,
    ):
        cfg = self._suite_eval_on_a_finished_harness_run(run_test, test_execution)
        started = []
        jobs = HostedHarnessJob.no_workspace_objects
        real_filter = jobs.filter

        def a_run_starts_during_the_job_read():
            run = TestExecution.objects.create(
                run_test=run_test,
                status=TestExecution.ExecutionStatus.PENDING,
                total_scenarios=1,
                total_calls=1,
            )
            CallExecution.objects.create(
                test_execution=run,
                scenario=scenario,
                phone_number="+1234567890",
                status=CallExecution.CallStatus.COMPLETED,
            )
            started.append(run)
            return False

        def job_filter(*args, **kwargs):
            if "test_execution__in" not in kwargs:
                return real_filter(*args, **kwargs)
            job_read = MagicMock()
            job_read.exclude.return_value.exists.side_effect = (
                a_run_starts_during_the_job_read
            )
            return job_read

        with patch.object(jobs, "filter", side_effect=job_filter):
            response = auth_client.post(
                f"/simulate/run-tests/{run_test.id}/run-new-evals/",
                {"select_all": True, "eval_config_ids": [str(cfg.id)]},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        mock_apply_async.assert_called_once_with(
            args=([str(call_execution.id)], [str(cfg.id)])
        )
        (run,) = started
        run.refresh_from_db()
        assert run.status == TestExecution.ExecutionStatus.PENDING
        test_execution.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.EVALUATING


# ============================================================================
# TestExecutionRerunSerializer Tests
# ============================================================================


@pytest.mark.unit
class TestTestExecutionRerunSerializer:
    """Tests for TestExecutionRerunSerializer validation."""

    def test_valid_with_select_all(self):
        from simulate.serializers.test_execution import TestExecutionRerunSerializer

        serializer = TestExecutionRerunSerializer(
            data={"rerun_type": "eval_only", "select_all": True}
        )
        assert serializer.is_valid()

    def test_valid_with_test_execution_ids(self):
        from simulate.serializers.test_execution import TestExecutionRerunSerializer

        serializer = TestExecutionRerunSerializer(
            data={
                "rerun_type": "call_and_eval",
                "test_execution_ids": [str(uuid.uuid4())],
            }
        )
        assert serializer.is_valid()

    def test_invalid_missing_both(self):
        from simulate.serializers.test_execution import TestExecutionRerunSerializer

        serializer = TestExecutionRerunSerializer(data={"rerun_type": "eval_only"})
        assert not serializer.is_valid()

    def test_invalid_rerun_type(self):
        from simulate.serializers.test_execution import TestExecutionRerunSerializer

        serializer = TestExecutionRerunSerializer(
            data={"rerun_type": "bad_type", "select_all": True}
        )
        assert not serializer.is_valid()


# ============================================================================
# TestExecutionBulkDeleteView Tests (new endpoint)
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestTestExecutionBulkDeleteView:
    """Tests for POST /simulate/run-tests/<uuid>/delete-test-executions/"""

    URL_TEMPLATE = "/simulate/run-tests/{}/delete-test-executions/"

    def test_delete_select_all(
        self,
        auth_client,
        run_test,
        test_execution,
        call_execution,
        test_execution_2,
        call_execution_te2,
    ):
        """Test deleting all test executions with select_all=True."""
        url = self.URL_TEMPLATE.format(run_test.id)
        response = auth_client.post(
            url,
            {"select_all": True},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["deleted_count"] == 2
        assert len(data["deleted_ids"]) == 2

        # Verify they're actually deleted
        assert TestExecution.objects.filter(run_test=run_test).count() == 0
        # Verify cascade deleted call executions
        assert (
            CallExecution.objects.filter(test_execution__run_test=run_test).count() == 0
        )

    def test_delete_specific_ids(
        self,
        auth_client,
        run_test,
        test_execution,
        call_execution,
        test_execution_2,
        call_execution_te2,
    ):
        """Test deleting specific test executions by IDs."""
        url = self.URL_TEMPLATE.format(run_test.id)
        response = auth_client.post(
            url,
            {"test_execution_ids": [str(test_execution.id)]},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["deleted_count"] == 1
        assert str(test_execution.id) in data["deleted_ids"]

        # test_execution_2 should still exist
        assert TestExecution.objects.filter(id=test_execution_2.id).exists()
        assert not TestExecution.objects.filter(id=test_execution.id).exists()

    def test_delete_select_all_with_exclusion(
        self,
        auth_client,
        run_test,
        test_execution,
        call_execution,
        test_execution_2,
        call_execution_te2,
    ):
        """Test select_all=True with test_execution_ids as exclusion list."""
        url = self.URL_TEMPLATE.format(run_test.id)
        response = auth_client.post(
            url,
            {
                "select_all": True,
                "test_execution_ids": [str(test_execution.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["deleted_count"] == 1
        assert str(test_execution_2.id) in data["deleted_ids"]

        # test_execution should still exist (excluded)
        assert TestExecution.objects.filter(id=test_execution.id).exists()

    def test_delete_blocks_running_executions(
        self,
        auth_client,
        run_test,
        test_execution,
        call_execution,
    ):
        """Test that running test executions cannot be deleted."""
        test_execution.status = TestExecution.ExecutionStatus.RUNNING
        test_execution.save()

        url = self.URL_TEMPLATE.format(run_test.id)
        response = auth_client.post(
            url,
            {"select_all": True},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        # Verify nothing was deleted
        assert TestExecution.objects.filter(id=test_execution.id).exists()

    def test_delete_missing_params(self, auth_client, run_test):
        """Test delete with neither select_all nor test_execution_ids."""
        url = self.URL_TEMPLATE.format(run_test.id)
        response = auth_client.post(
            url,
            {},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_delete_rejects_unknown_fields(self, auth_client, run_test):
        """Unknown request fields should fail before matching executions."""
        url = self.URL_TEMPLATE.format(run_test.id)
        response = auth_client.post(
            url,
            {"select_all": True, "legacy_extra": "should-not-be-accepted"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["status"] is False
        assert response.data["details"]["legacy_extra"] == ["Unknown field."]

    def test_delete_nonexistent_run_test(self, auth_client):
        """Test delete with non-existent run_test_id."""
        url = self.URL_TEMPLATE.format(uuid.uuid4())
        response = auth_client.post(
            url,
            {"select_all": True},
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_delete_unauthenticated(self, api_client, run_test):
        """Test delete without authentication."""
        url = self.URL_TEMPLATE.format(run_test.id)
        response = api_client.post(
            url,
            {"select_all": True},
            format="json",
        )

        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_delete_no_matching_test_executions(self, auth_client, run_test):
        """Test delete when no test executions match."""
        url = self.URL_TEMPLATE.format(run_test.id)
        response = auth_client.post(
            url,
            {"test_execution_ids": [str(uuid.uuid4())]},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.integration
@pytest.mark.api
class TestTestExecutionDeleteView:
    """Tests for DELETE /simulate/test-executions/<uuid>/delete/.

    Happy-path child-cascade coverage lives in
    ``test_call_execution_action_scope.TestCallExecutionActionScope
    ::test_test_execution_delete_soft_deletes_child_call_execution``, and
    cross-tenant coverage lives beside it. This class fills the remaining
    not-found + unauthenticated gaps.
    """

    def test_test_execution_delete_not_found_returns_404(self, auth_client):
        response = auth_client.delete(
            f"/simulate/test-executions/{uuid.uuid4()}/delete/"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert "not found" in str(response.content).lower()

    def test_test_execution_delete_unauthenticated_returns_401(
        self, api_client, test_execution
    ):
        response = api_client.delete(
            f"/simulate/test-executions/{test_execution.id}/delete/"
        )

        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )
        test_execution.refresh_from_db()
        assert test_execution.deleted is False


# ============================================================================
# RunTestEvalExplanationSummaryRefreshView Tests
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestEvalExplanationSummaryRefreshView:
    """Tests for POST /simulate/test-executions/<uuid>/eval-explanation-summary/refresh/"""

    URL_TEMPLATE = "/simulate/test-executions/{}/eval-explanation-summary/refresh/"

    @patch(
        "simulate.views.run_test.run_eval_summary_task.apply_async",
        side_effect=TimeoutError("temporal dispatch timed out"),
    )
    def test_eval_explanation_refresh_that_cannot_queue_keeps_the_summary_it_had(
        self, mock_apply_async, auth_client, test_execution
    ):
        # A current summary stays current when the refresh could not be
        # queued; it is never left running with no job behind it.
        test_execution.eval_explanation_summary_status = (
            EvalExplanationSummaryStatus.COMPLETED
        )
        test_execution.save(update_fields=["eval_explanation_summary_status"])

        url = self.URL_TEMPLATE.format(test_execution.id)
        response = auth_client.post(url, {}, format="json")

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        mock_apply_async.assert_called_once()
        # The run, and the press's stamp the job claims by.
        handed_id, handed_stamp = mock_apply_async.call_args.kwargs["args"]
        assert handed_id == str(test_execution.id)
        assert parse_datetime(handed_stamp) is not None

        test_execution.refresh_from_db()
        assert (
            test_execution.eval_explanation_summary_status
            == EvalExplanationSummaryStatus.COMPLETED
        )


@pytest.mark.integration
@pytest.mark.api
class TestOptimiserAnalysisRefreshView:
    URL_TEMPLATE = "/simulate/test-executions/{}/optimiser-analysis/refresh/"

    # A one-call run: let it past Debug failures' rule, which
    # test_optimiser_analysis_refusals.py covers.
    @patch(
        "tracer.services.simulation_investigation.debug_failures_refusal",
        return_value=None,
    )
    @patch("simulate.utils.agent_optimiser.prepare_simulation_analysis_input")
    @patch("simulate.tasks.agent_optimiser_tasks.execute_optimiser_run")
    def test_optimiser_analysis_refresh_marks_failed_when_dispatch_fails(
        self,
        mock_task,
        mock_prepare,
        _mock_rule,
        auth_client,
        test_execution,
        call_execution,
    ):
        from simulate.models import AgentOptimiserRun

        mock_prepare.return_value = {"test_execution_id": str(test_execution.id)}
        mock_task.delay.side_effect = TimeoutError("temporal dispatch timed out")

        response = auth_client.post(
            self.URL_TEMPLATE.format(test_execution.id), {}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.data["status"] is True
        assert (
            response.data["result"]["status"]
            == AgentOptimiserRun.OptimiserStatus.FAILED
        )
        mock_task.delay.assert_called_once()

        run = AgentOptimiserRun.objects.order_by("-created_at").first()
        assert run is not None
        assert run.status == AgentOptimiserRun.OptimiserStatus.FAILED
        assert (run.metadata or {}).get("error", {}).get("dispatch_error") == (
            "temporal dispatch timed out"
        )


# ============================================================================


# ============================================================================
# An eval-only rerun whose dispatch fails puts back only what nothing replaced
# ============================================================================

# A verdict the rerun's own job stored for the call: the dispatch can fail after the job runner already took the job
# (a timeout on the reply), and the job then grades the call before, or while, the request puts the old slots back.
LANDED = {"score": 0.4, "output": "graded by the job the failed dispatch started"}


def _eval_only_rerun_of(route, run_test, test_execution, call_execution):
    """The URL and body of an eval-only rerun of one call, by the chosen-calls or the whole-runs route."""
    if route == "chosen-calls":
        return (
            f"/simulate/test-executions/{test_execution.id}/rerun-calls/",
            {"rerun_type": "eval_only", "call_execution_ids": [str(call_execution.id)]},
        )
    return (
        f"/simulate/run-tests/{run_test.id}/rerun-test-executions/",
        {"rerun_type": "eval_only", "test_execution_ids": [str(test_execution.id)]},
    )


@pytest.mark.parametrize("route", ["chosen-calls", "whole-runs"])
def test_a_verdict_the_job_stored_before_the_dispatch_failed_is_not_put_back_over(
    route, auth_client, run_test, test_execution, call_execution
):
    def job_lands_then_reply_times_out(**_kwargs):
        CallExecution.objects.filter(id=call_execution.id).update(
            eval_outputs={"eval1": LANDED}
        )
        raise TimeoutError("temporal dispatch timed out")

    url, body = _eval_only_rerun_of(route, run_test, test_execution, call_execution)
    with patch(
        "simulate.temporal.client.rerun_call_executions",
        side_effect=job_lands_then_reply_times_out,
    ):
        response = auth_client.post(url, body, format="json")

    assert response.status_code == status.HTTP_200_OK
    call_execution.refresh_from_db()
    assert call_execution.eval_outputs == {"eval1": LANDED}
    assert call_execution.call_metadata["rerun_dispatch_failed"] == (
        "temporal dispatch timed out"
    )


@pytest.mark.parametrize("route", ["chosen-calls", "whole-runs"])
def test_the_put_back_reads_the_calls_verdicts_under_their_lock(
    route, auth_client, run_test, test_execution, call_execution
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    with CaptureQueriesContext(connection) as queries:
        dispatched_at = []

        def reply_times_out(**_kwargs):
            dispatched_at.append(len(queries.captured_queries))
            raise TimeoutError("temporal dispatch timed out")

        url, body = _eval_only_rerun_of(route, run_test, test_execution, call_execution)
        with patch(
            "simulate.temporal.client.rerun_call_executions",
            side_effect=reply_times_out,
        ):
            response = auth_client.post(url, body, format="json")

    assert response.status_code == status.HTTP_200_OK
    [start] = dispatched_at
    locked_after_the_dispatch = [
        query["sql"]
        for query in queries.captured_queries[start:]
        if 'FROM "simulate_call_execution"' in query["sql"]
        and '"simulate_call_execution"."eval_outputs"' in query["sql"]
        and "FOR UPDATE" in query["sql"]
    ]
    assert locked_after_the_dispatch
    call_execution.refresh_from_db()
    assert call_execution.eval_outputs == {"eval1": {"score": 0.9}}


@pytest.mark.parametrize("route", ["chosen-calls", "whole-runs"])
def test_a_placeholder_another_request_put_in_an_emptied_slot_stays_with_its_flags(
    route, auth_client, run_test, test_execution, call_execution
):
    def another_request_queues_then_reply_times_out(**_kwargs):
        call = CallExecution.objects.get(id=call_execution.id)
        # What every placeholder writer writes in one go: the slot pending, the call started and not complete.
        call.eval_outputs = {"eval1": {"status": "pending"}}
        call.call_metadata = {
            **call.call_metadata,
            "eval_started": True,
            "eval_completed": False,
        }
        call.save(update_fields=["eval_outputs", "call_metadata"])
        raise TimeoutError("temporal dispatch timed out")

    url, body = _eval_only_rerun_of(route, run_test, test_execution, call_execution)
    with patch(
        "simulate.temporal.client.rerun_call_executions",
        side_effect=another_request_queues_then_reply_times_out,
    ):
        response = auth_client.post(url, body, format="json")

    assert response.status_code == status.HTTP_200_OK
    call_execution.refresh_from_db()
    assert call_execution.eval_outputs == {"eval1": {"status": "pending"}}
    assert call_execution.call_metadata["eval_started"] is True
    assert call_execution.call_metadata["eval_completed"] is False
    assert call_execution.call_metadata["rerun_dispatch_failed"] == (
        "temporal dispatch timed out"
    )


@pytest.mark.parametrize("route", ["chosen-calls", "whole-runs"])
def test_tool_outputs_written_after_the_rerun_began_are_not_written_back(
    route, auth_client, run_test, test_execution, call_execution
):
    call_execution.tool_outputs = {"lookup": {"score": 0.2}}
    call_execution.save(update_fields=["tool_outputs"])
    fresh = {"lookup": {"score": 1.0, "output": "the tool evaluation's own"}}

    def tool_evaluation_writes_then_reply_times_out(**_kwargs):
        CallExecution.objects.filter(id=call_execution.id).update(tool_outputs=fresh)
        raise TimeoutError("temporal dispatch timed out")

    url, body = _eval_only_rerun_of(route, run_test, test_execution, call_execution)
    with patch(
        "simulate.temporal.client.rerun_call_executions",
        side_effect=tool_evaluation_writes_then_reply_times_out,
    ):
        response = auth_client.post(url, body, format="json")

    assert response.status_code == status.HTTP_200_OK
    call_execution.refresh_from_db()
    assert call_execution.tool_outputs == fresh


@pytest.mark.parametrize("route", ["chosen-calls", "whole-runs"])
def test_when_nothing_touched_the_call_every_emptied_slot_gets_its_row_back(
    route, auth_client, run_test, test_execution, call_execution
):
    harness = {"source": "harness", "score": 1.0, "output": "sub-goal met"}
    before = {"eval1": {"score": 0.9}, "eval2": {"score": 0.1}, "h1": harness}
    call_execution.eval_outputs = before
    call_execution.save(update_fields=["eval_outputs"])

    url, body = _eval_only_rerun_of(route, run_test, test_execution, call_execution)
    with patch(
        "simulate.temporal.client.rerun_call_executions",
        side_effect=TimeoutError("temporal dispatch timed out"),
    ):
        response = auth_client.post(url, body, format="json")

    assert response.status_code == status.HTTP_200_OK
    call_execution.refresh_from_db()
    assert call_execution.eval_outputs == before
    assert call_execution.call_metadata["eval_started"] is True
    assert call_execution.call_metadata["eval_completed"] is True
    assert call_execution.call_metadata["rerun_dispatch_failed"] == (
        "temporal dispatch timed out"
    )


@pytest.mark.django_db(transaction=True)
def test_the_put_back_waits_for_a_writer_holding_the_call_and_keeps_its_verdict(
    call_execution,
):
    import threading

    from django.db import connection, transaction

    from simulate.services.call_rerun import restore_eval_only_rerun_state

    # The call as an eval-only rerun leaves it: its platform slot emptied, the old row in the snapshot.
    CallExecutionSnapshot.objects.create(
        call_execution=call_execution,
        rerun_type=CallExecutionSnapshot.RerunType.EVAL_ONLY,
        eval_outputs={"eval1": {"score": 0.9}},
    )
    CallExecution.objects.filter(id=call_execution.id).update(eval_outputs={})
    holding, release, put_back_done = (threading.Event() for _ in range(3))

    def writer():
        # A grading that holds the call's row while it stores its verdict, on its own connection.
        try:
            with transaction.atomic():
                call = CallExecution.objects.select_for_update().get(
                    id=call_execution.id
                )
                holding.set()
                release.wait(timeout=30)
                call.eval_outputs = {"eval1": LANDED}
                call.save(update_fields=["eval_outputs"])
        finally:
            connection.close()

    def put_back():
        try:
            restore_eval_only_rerun_state(
                [str(call_execution.id)], "temporal dispatch timed out"
            )
        finally:
            put_back_done.set()
            connection.close()

    holder = threading.Thread(target=writer)
    holder.start()
    assert holding.wait(timeout=30)
    restorer = threading.Thread(target=put_back)
    restorer.start()
    # While the writer holds the call, the put-back cannot finish.
    assert not put_back_done.wait(timeout=2)
    release.set()
    holder.join(timeout=30)
    restorer.join(timeout=30)

    assert put_back_done.is_set()
    call_execution.refresh_from_db()
    assert call_execution.eval_outputs == {"eval1": LANDED}
    assert call_execution.call_metadata["rerun_dispatch_failed"] == (
        "temporal dispatch timed out"
    )


# ============================================================================
# Bulk Rerun Concurrency Guard Tests
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestBulkRerunConcurrencyGuard:
    """Deterministic concurrency, rollback, stale-claim recovery, and cross-path
    tests for POST /simulate/run-tests/<uuid>/rerun-test-executions/."""

    BULK_URL = "/simulate/run-tests/{}/rerun-test-executions/"
    CALLS_URL = "/simulate/test-executions/{}/rerun-calls/"
    CANCEL_URL = "/simulate/test-executions/{}/cancel/"
    CLAIM_KEY = "bulk_rerun_claim"
    CONFLICT_CODE = "rerun_in_progress"
    CONFLICT_MESSAGE = "A rerun is already in progress for this execution."
    PENDING_CONFLICT_MESSAGE = (
        "An earlier call rerun left calls pending; rerun calls or cancel first."
    )

    @staticmethod
    def _make_completed_calls(test_execution, scenario, count):
        return [
            CallExecution.objects.create(
                test_execution=test_execution,
                scenario=scenario,
                phone_number="+1234567890",
                status=CallExecution.CallStatus.COMPLETED,
                service_provider_call_id=f"provider-call-{idx}",
                started_at=timezone.now() - timedelta(minutes=5),
                completed_at=timezone.now() - timedelta(minutes=4),
                eval_outputs={"eval1": {"score": 0.9}},
                call_metadata={
                    "base_prompt": "You are a test agent",
                    "voice_settings": {"provider": "elevenlabs"},
                    "call_direction": "inbound",
                    "eval_started": True,
                    "eval_completed": True,
                },
            )
            for idx in range(count)
        ]

    @staticmethod
    def _make_hosted_job(test_execution, state):
        run_test = test_execution.run_test
        return HostedHarnessJob.no_workspace_objects.create(
            organization=run_test.organization,
            workspace=run_test.workspace,
            run_id=uuid.uuid4(),
            idempotency_key=f"bulk-guard-{uuid.uuid4()}",
            request_digest=f"sha256:{'0' * 64}",
            schema_version="1.4",
            payload={},
            state=state,
            seed=1,
            scenario_count=1,
            artifact_level="standard",
            max_artifact_bytes=1,
            deadline_at=timezone.now() + timedelta(hours=1),
            run_test=run_test,
            test_execution=test_execution,
        )

    @pytest.mark.parametrize("rerun_type", ["call_and_eval", "eval_only"])
    @patch("simulate.views.run_test._voice_sim_gate_response", return_value=None)
    @patch("simulate.views.run_test._hosted_execution_eligible", return_value=False)
    def test_overlapping_bulk_rerun_during_dispatch_window_is_refused_with_409(
        self,
        _mock_hosted,
        _mock_voice_gate,
        rerun_type,
        auth_client,
        run_test,
        test_execution,
        scenario,
    ):
        """A second bulk rerun arriving while Request A is between DB commit and
        Temporal dispatch completion is refused with 409 and starts zero calls."""
        self._make_completed_calls(test_execution, scenario, 30)
        url = self.BULK_URL.format(run_test.id)
        payload = {
            "rerun_type": rerun_type,
            "test_execution_ids": [str(test_execution.id)],
        }
        nested_responses = []
        mid_dispatch_state = {}

        def dispatch_with_concurrent_overlap(**kwargs):
            row = TestExecution.no_workspace_objects.get(id=test_execution.id)
            mid_dispatch_state["status"] = row.status
            mid_dispatch_state["picked_up"] = row.picked_up_by_executor
            mid_dispatch_state["has_claim"] = self.CLAIM_KEY in (
                row.execution_metadata or {}
            )
            nested_responses.append(auth_client.post(url, payload, format="json"))
            return {"workflow_id": "wf-A", "merged": False}

        with patch(
            "simulate.temporal.client.rerun_call_executions",
            side_effect=dispatch_with_concurrent_overlap,
        ) as mock_rerun:
            response_a = auth_client.post(url, payload, format="json")

        assert response_a.status_code == status.HTTP_200_OK
        assert response_a.json()["overall_success_count"] == 30
        assert len(nested_responses) == 1
        response_b = nested_responses[0]
        assert response_b.status_code == status.HTTP_409_CONFLICT
        body_b = response_b.json()
        assert body_b["status"] is False
        assert body_b["code"] == self.CONFLICT_CODE
        assert body_b["result"] == self.CONFLICT_MESSAGE

        expected_mid_status = (
            TestExecution.ExecutionStatus.EVALUATING
            if rerun_type == "eval_only"
            else TestExecution.ExecutionStatus.RUNNING
        )
        assert mid_dispatch_state == {
            "status": expected_mid_status,
            "picked_up": True,
            "has_claim": True,
        }
        assert mock_rerun.call_count == 1
        assert (
            CallExecutionSnapshot.objects.filter(
                call_execution__test_execution=test_execution
            ).count()
            == 30
        )
        if rerun_type == "call_and_eval":
            assert (
                CreateCallExecution.objects.filter(
                    call_execution__test_execution=test_execution
                ).count()
                == 30
            )
        test_execution.refresh_from_db()
        assert test_execution.status == expected_mid_status
        assert test_execution.execution_metadata["active_rerun_workflow_id"] == "wf-A"
        assert self.CLAIM_KEY not in test_execution.execution_metadata

    @pytest.mark.django_db(transaction=True)
    @patch("simulate.views.run_test._voice_sim_gate_response", return_value=None)
    @patch("simulate.views.run_test._hosted_execution_eligible", return_value=False)
    @patch("simulate.temporal.client.rerun_call_executions")
    def test_concurrent_bulk_rerun_hitting_held_row_lock_fails_fast_with_409(
        self,
        mock_rerun,
        _mock_hosted,
        _mock_voice_gate,
        auth_client,
        run_test,
        test_execution,
        call_execution,
    ):
        """A bulk rerun encountering a held PostgreSQL FOR UPDATE lock on
        TestExecution fails fast with 409 rather than blocking or double-resetting."""
        import threading

        from django.db import connections, transaction

        holding = threading.Event()
        release = threading.Event()
        errors = []

        def hold_execution_row():
            try:
                with transaction.atomic():
                    TestExecution.no_workspace_objects.select_for_update().get(
                        id=test_execution.id
                    )
                    holding.set()
                    release.wait(timeout=30)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                connections.close_all()

        holder = threading.Thread(target=hold_execution_row)
        holder.start()
        try:
            assert holding.wait(timeout=10)
            response = auth_client.post(
                self.BULK_URL.format(run_test.id),
                {
                    "rerun_type": "call_and_eval",
                    "test_execution_ids": [str(test_execution.id)],
                },
                format="json",
            )
        finally:
            release.set()
            holder.join(timeout=10)

        assert not errors
        assert response.status_code == status.HTTP_409_CONFLICT
        assert response.json()["code"] == self.CONFLICT_CODE
        mock_rerun.assert_not_called()
        assert CallExecutionSnapshot.objects.count() == 0
        assert CreateCallExecution.objects.count() == 0
        call_execution.refresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.COMPLETED

    @pytest.mark.django_db(transaction=True)
    @patch("simulate.views.run_test._voice_sim_gate_response", return_value=None)
    @patch("simulate.views.run_test._hosted_execution_eligible", return_value=False)
    def test_two_threads_racing_bulk_rerun_start_exactly_one_workflow(
        self,
        _mock_hosted,
        _mock_voice_gate,
        user,
        workspace,
        run_test,
        test_execution,
        scenario,
    ):
        """Two threads synchronized at a barrier racing on the same execution
        yield one 200 and one 409 with exactly one dispatch and one reset pass."""
        import threading

        from django.db import connections

        from conftest import WorkspaceAwareAPIClient

        self._make_completed_calls(test_execution, scenario, 10)
        url = self.BULK_URL.format(run_test.id)
        payload = {
            "rerun_type": "call_and_eval",
            "test_execution_ids": [str(test_execution.id)],
        }
        barrier = threading.Barrier(2)
        dispatch_lock = threading.Lock()
        dispatched = []
        results = []
        errors = []

        clients = []
        for _ in range(2):
            client = WorkspaceAwareAPIClient()
            client.force_authenticate(user=user)
            client.set_workspace(workspace)
            clients.append(client)

        def fake_dispatch(**kwargs):
            with dispatch_lock:
                dispatched.append(kwargs)
                idx = len(dispatched)
            return {"workflow_id": f"wf-race-{idx}", "merged": False}

        def worker(client):
            try:
                barrier.wait(timeout=10)
                resp = client.post(url, payload, format="json")
                results.append(resp.status_code)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                connections.close_all()

        try:
            with patch(
                "simulate.temporal.client.rerun_call_executions",
                side_effect=fake_dispatch,
            ):
                threads = [
                    threading.Thread(target=worker, args=(client,))
                    for client in clients
                ]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=30)
        finally:
            for client in clients:
                client.stop_workspace_injection()

        assert not errors
        assert sorted(results) == [status.HTTP_200_OK, status.HTTP_409_CONFLICT]
        assert len(dispatched) == 1
        assert (
            CallExecutionSnapshot.objects.filter(
                call_execution__test_execution=test_execution
            ).count()
            == 10
        )
        assert (
            CreateCallExecution.objects.filter(
                call_execution__test_execution=test_execution
            ).count()
            == 10
        )

    @pytest.mark.django_db(transaction=True)
    @patch("simulate.views.run_test._voice_sim_gate_response", return_value=None)
    def test_bulk_rerun_refuses_evaluating_and_hosted_overlap_and_clears_hosted_claim_on_finalize(
        self,
        _mock_voice_gate,
        monkeypatch,
        auth_client,
        run_test,
        test_execution,
        call_execution,
    ):
        """EVALUATING runs are refused in both modes; hosted call_and_eval overlap
        returns 409; finalize_hosted_execution clears claim/workflow metadata so
        the next rerun succeeds immediately without a 5-minute lockout."""
        import asyncio

        from simulate.temporal.activities import hosted_runner
        from simulate.temporal.types.hosted_runner import FinalizeRunnerInput

        url = self.BULK_URL.format(run_test.id)

        # Part A: EVALUATING refuses both eval_only and call_and_eval.
        test_execution.status = TestExecution.ExecutionStatus.EVALUATING
        test_execution.save(update_fields=["status"])
        with patch("simulate.temporal.client.rerun_call_executions") as mock_rerun:
            for mode in ("eval_only", "call_and_eval"):
                resp = auth_client.post(
                    url,
                    {
                        "rerun_type": mode,
                        "test_execution_ids": [str(test_execution.id)],
                    },
                    format="json",
                )
                assert resp.status_code == status.HTTP_409_CONFLICT
                assert resp.json()["code"] == self.CONFLICT_CODE
            mock_rerun.assert_not_called()

        # Part B: Hosted call_and_eval overlap returns 409 during dispatch.
        test_execution.status = TestExecution.ExecutionStatus.COMPLETED
        test_execution.save(update_fields=["status"])
        nested = []

        def hosted_dispatch_with_overlap(te, call_ids, **_kwargs):
            nested.append(
                auth_client.post(
                    url,
                    {
                        "rerun_type": "call_and_eval",
                        "test_execution_ids": [str(te.id)],
                    },
                    format="json",
                )
            )
            return f"sim-runner-{te.id}"

        with (
            patch(
                "simulate.views.run_test._hosted_execution_eligible", return_value=True
            ),
            patch(
                "simulate.views.run_test._dispatch_hosted_rerun",
                side_effect=hosted_dispatch_with_overlap,
            ) as mock_hosted_dispatch,
        ):
            resp_a = auth_client.post(
                url,
                {
                    "rerun_type": "call_and_eval",
                    "test_execution_ids": [str(test_execution.id)],
                },
                format="json",
            )

        assert resp_a.status_code == status.HTTP_200_OK
        assert len(nested) == 1
        assert nested[0].status_code == status.HTTP_409_CONFLICT
        assert mock_hosted_dispatch.call_count == 1

        # Part C: Simulated pre-Tx2 crash leaves claim on RUNNING hosted execution;
        # finalize_hosted_execution clears both keys so immediate rerun succeeds.
        async def _inline(fn, /, *args, **kwargs):
            return fn(*args, **kwargs)

        monkeypatch.setattr(hosted_runner, "_run_db", _inline)
        monkeypatch.setenv("DJANGO_ALLOW_ASYNC_UNSAFE", "true")

        test_execution.refresh_from_db()
        test_execution.status = TestExecution.ExecutionStatus.RUNNING
        test_execution.picked_up_by_executor = True
        test_execution.execution_metadata = {
            self.CLAIM_KEY: {
                "token": "crash-before-tx2",
                "rerun_type": "call_and_eval",
                "workflow_id": f"sim-runner-{test_execution.id}",
                "claimed_at": timezone.now().isoformat(),
            },
            "active_rerun_workflow_id": f"sim-runner-{test_execution.id}",
        }
        test_execution.save(
            update_fields=["status", "picked_up_by_executor", "execution_metadata"]
        )

        asyncio.run(
            hosted_runner.finalize_hosted_execution(
                FinalizeRunnerInput(
                    test_execution_id=str(test_execution.id),
                    job_phase="failed",
                    status_reason="runner_error",
                )
            )
        )
        test_execution.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.FAILED
        assert test_execution.picked_up_by_executor is False
        assert self.CLAIM_KEY not in (test_execution.execution_metadata or {})
        assert "active_rerun_workflow_id" not in (
            test_execution.execution_metadata or {}
        )

        with (
            patch(
                "simulate.views.run_test._hosted_execution_eligible", return_value=True
            ),
            patch(
                "simulate.views.run_test._dispatch_hosted_rerun",
                return_value=f"sim-runner-{test_execution.id}",
            ) as mock_next_dispatch,
        ):
            retry_resp = auth_client.post(
                url,
                {
                    "rerun_type": "call_and_eval",
                    "test_execution_ids": [str(test_execution.id)],
                },
                format="json",
            )
        assert retry_resp.status_code == status.HTTP_200_OK
        mock_next_dispatch.assert_called_once()

    @patch("simulate.views.run_test._voice_sim_gate_response", return_value=None)
    @patch("simulate.views.run_test._hosted_execution_eligible", return_value=False)
    def test_bulk_rerun_dispatch_failure_rollback_and_ambiguous_timeout_adoption(
        self,
        _mock_hosted,
        _mock_voice_gate,
        auth_client,
        run_test,
        test_execution,
        call_execution,
    ):
        """Clean dispatch failures release the claim so retry succeeds; ambiguous
        TimeoutError where the workflow is live or a call progressed adopts the
        workflow ID and keeps the run locked so retry returns 409."""
        url = self.BULK_URL.format(run_test.id)

        # 1. Clean call_and_eval failure -> rollback -> immediate retry succeeds.
        with (
            patch(
                "simulate.temporal.client.rerun_call_executions",
                side_effect=RuntimeError("temporal unavailable"),
            ),
            patch(
                "simulate.temporal.client.is_workflow_running",
                return_value=False,
                create=True,
            ),
        ):
            fail_resp = auth_client.post(
                url,
                {
                    "rerun_type": "call_and_eval",
                    "test_execution_ids": [str(test_execution.id)],
                },
                format="json",
            )
        assert fail_resp.status_code == status.HTTP_200_OK
        assert (
            fail_resp.json()["results"][0]["dispatch_error"] == "temporal unavailable"
        )
        test_execution.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.FAILED
        assert test_execution.picked_up_by_executor is False
        assert self.CLAIM_KEY not in (test_execution.execution_metadata or {})
        assert (
            CreateCallExecution.objects.filter(call_execution=call_execution).count()
            == 0
        )

        with patch(
            "simulate.temporal.client.rerun_call_executions",
            return_value={"workflow_id": "wf-retry-ok", "merged": False},
        ):
            retry_ok = auth_client.post(
                url,
                {
                    "rerun_type": "call_and_eval",
                    "test_execution_ids": [str(test_execution.id)],
                },
                format="json",
            )
        assert retry_ok.status_code == status.HTTP_200_OK

        # 2. Ambiguous TimeoutError (call_and_eval): live workflow -> adopt directly
        # without sending an async cancel that would race rollback/retries.
        test_execution.status = TestExecution.ExecutionStatus.COMPLETED
        test_execution.execution_metadata = {}
        test_execution.save(update_fields=["status", "execution_metadata"])
        call_execution.status = CallExecution.CallStatus.COMPLETED
        call_execution.save(update_fields=["status"])
        CreateCallExecution.objects.filter(call_execution=call_execution).delete()

        with (
            patch(
                "simulate.temporal.client.rerun_call_executions",
                side_effect=TimeoutError("rpc deadline exceeded"),
            ),
            patch(
                "simulate.temporal.client.is_workflow_running",
                return_value=True,
                create=True,
            ),
            patch(
                "simulate.temporal.client.cancel_workflow",
                return_value=True,
            ) as mock_cancel,
        ):
            ambig_resp = auth_client.post(
                url,
                {
                    "rerun_type": "call_and_eval",
                    "test_execution_ids": [str(test_execution.id)],
                },
                format="json",
            )
        assert ambig_resp.status_code == status.HTTP_200_OK
        mock_cancel.assert_not_called()
        test_execution.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.RUNNING
        assert self.CLAIM_KEY not in test_execution.execution_metadata
        adopted_wf = test_execution.execution_metadata.get("active_rerun_workflow_id")
        assert adopted_wf and str(test_execution.id) in adopted_wf
        assert (
            CreateCallExecution.objects.filter(call_execution=call_execution).count()
            == 1
        )

        with patch("simulate.temporal.client.rerun_call_executions") as mock_second:
            retry_blocked = auth_client.post(
                url,
                {
                    "rerun_type": "call_and_eval",
                    "test_execution_ids": [str(test_execution.id)],
                },
                format="json",
            )
        assert retry_blocked.status_code == status.HTTP_409_CONFLICT
        mock_second.assert_not_called()

        # 3. Ambiguous TimeoutError (eval_only) where verdict already landed:
        # slot-only put-back keeps LANDED + stamps call_metadata["rerun_dispatch_failed"],
        # AND TestExecution adopts workflow_id and stays EVALUATING so retry gets 409.
        test_execution.status = TestExecution.ExecutionStatus.COMPLETED
        test_execution.execution_metadata = {}
        test_execution.save(update_fields=["status", "execution_metadata"])
        call_execution.status = CallExecution.CallStatus.COMPLETED
        call_execution.eval_outputs = {"eval1": {"score": 0.9}}
        call_execution.call_metadata = {
            **(call_execution.call_metadata or {}),
            "eval_started": True,
            "eval_completed": True,
        }
        call_execution.save(update_fields=["status", "eval_outputs", "call_metadata"])

        def land_verdict_then_timeout(**_kwargs):
            CallExecution.objects.filter(id=call_execution.id).update(
                eval_outputs={"eval1": LANDED}
            )
            raise TimeoutError("eval dispatch timed out")

        with (
            patch(
                "simulate.temporal.client.rerun_call_executions",
                side_effect=land_verdict_then_timeout,
            ),
            patch(
                "simulate.temporal.client.is_workflow_running",
                return_value=False,
                create=True,
            ),
        ):
            eval_ambig = auth_client.post(
                url,
                {
                    "rerun_type": "eval_only",
                    "test_execution_ids": [str(test_execution.id)],
                },
                format="json",
            )
        assert eval_ambig.status_code == status.HTTP_200_OK
        call_execution.refresh_from_db()
        assert call_execution.eval_outputs == {"eval1": LANDED}
        assert (
            call_execution.call_metadata["rerun_dispatch_failed"]
            == "eval dispatch timed out"
        )
        test_execution.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.EVALUATING
        assert self.CLAIM_KEY not in test_execution.execution_metadata
        assert test_execution.execution_metadata.get("active_rerun_workflow_id")

        with patch("simulate.temporal.client.rerun_call_executions") as mock_eval_retry:
            eval_retry = auth_client.post(
                url,
                {
                    "rerun_type": "eval_only",
                    "test_execution_ids": [str(test_execution.id)],
                },
                format="json",
            )
        assert eval_retry.status_code == status.HTTP_409_CONFLICT
        mock_eval_retry.assert_not_called()

        # 4. Ambiguous TimeoutError (call_and_eval) where Temporal probe is False
        # but a call already transitioned to ONGOING -> adopt and keep RUNNING.
        test_execution.status = TestExecution.ExecutionStatus.COMPLETED
        test_execution.execution_metadata = {}
        test_execution.save(update_fields=["status", "execution_metadata"])
        call_execution.status = CallExecution.CallStatus.COMPLETED
        call_execution.save(update_fields=["status"])
        CreateCallExecution.objects.filter(call_execution=call_execution).delete()

        def progress_call_then_timeout(**_kwargs):
            CallExecution.objects.filter(id=call_execution.id).update(
                status=CallExecution.CallStatus.ONGOING
            )
            raise TimeoutError("transport dropped")

        with (
            patch(
                "simulate.temporal.client.rerun_call_executions",
                side_effect=progress_call_then_timeout,
            ),
            patch(
                "simulate.temporal.client.is_workflow_running",
                return_value=False,
                create=True,
            ),
        ):
            prog_resp = auth_client.post(
                url,
                {
                    "rerun_type": "call_and_eval",
                    "test_execution_ids": [str(test_execution.id)],
                },
                format="json",
            )
        assert prog_resp.status_code == status.HTTP_200_OK
        test_execution.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.RUNNING
        assert test_execution.execution_metadata.get("active_rerun_workflow_id")
        assert (
            CreateCallExecution.objects.filter(call_execution=call_execution).count()
            == 1
        )

    @patch("simulate.views.run_test._voice_sim_gate_response", return_value=None)
    @patch("simulate.views.run_test._hosted_execution_eligible", return_value=False)
    def test_bulk_rerun_prepare_db_failure_and_create_call_non_db_failure_isolation(
        self,
        _mock_hosted,
        _mock_voice_gate,
        auth_client,
        run_test,
        test_execution,
        call_execution,
        call_execution_2,
    ):
        """A DB failure mid-Tx1 rolls back all call/queue/snapshot/execution
        writes; a non-DB error in _create_rerun_call_execution isolates only the
        failing call without touching its row, transcripts, or snapshots."""
        from simulate.models.test_execution import CallTranscript
        from simulate.views import run_test as run_test_view

        url = self.BULK_URL.format(run_test.id)

        # Part A: OperationalError on bulk_update rolls back entire Tx1.
        with (
            patch.object(
                CallExecution.objects,
                "bulk_update",
                side_effect=OperationalError("statement timeout"),
            ),
            patch("simulate.temporal.client.rerun_call_executions") as mock_rerun,
        ):
            resp_err = auth_client.post(
                url,
                {
                    "rerun_type": "call_and_eval",
                    "test_execution_ids": [str(test_execution.id)],
                },
                format="json",
            )

        assert resp_err.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        mock_rerun.assert_not_called()
        test_execution.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.COMPLETED
        assert self.CLAIM_KEY not in (test_execution.execution_metadata or {})
        assert CreateCallExecution.objects.count() == 0
        assert CallExecutionSnapshot.objects.count() == 0
        call_execution.refresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.COMPLETED

        # Part B: Non-DB RuntimeError in _create_rerun_call_execution on first call.
        ordered_calls = sorted([call_execution, call_execution_2], key=lambda c: c.id)
        failing_call, healthy_call = ordered_calls[0], ordered_calls[1]
        for call in ordered_calls:
            CallTranscript.objects.create(
                call_execution=call,
                speaker_role=CallTranscript.SpeakerRole.USER,
                content="Hello there",
            )

        real_create = run_test_view._create_rerun_call_execution

        def fail_first_call(call):
            if call.id == failing_call.id:
                raise RuntimeError("missing phone config")
            return real_create(call)

        with (
            patch.object(
                run_test_view,
                "_create_rerun_call_execution",
                side_effect=fail_first_call,
            ),
            patch(
                "simulate.temporal.client.rerun_call_executions",
                return_value={"workflow_id": "wf-partial", "merged": False},
            ) as mock_partial_dispatch,
        ):
            resp_partial = auth_client.post(
                url,
                {
                    "rerun_type": "call_and_eval",
                    "test_execution_ids": [str(test_execution.id)],
                },
                format="json",
            )

        assert resp_partial.status_code == status.HTTP_200_OK
        data = resp_partial.json()
        assert data["overall_success_count"] == 1
        assert data["overall_failure_count"] == 1
        assert mock_partial_dispatch.call_count == 1
        assert mock_partial_dispatch.call_args.kwargs["call_execution_ids"] == [
            str(healthy_call.id)
        ]

        failing_call.refresh_from_db()
        healthy_call.refresh_from_db()
        assert failing_call.status == CallExecution.CallStatus.COMPLETED
        assert CallTranscript.objects.filter(call_execution=failing_call).count() == 1
        assert (
            CallExecutionSnapshot.objects.filter(call_execution=failing_call).count()
            == 0
        )
        assert (
            CreateCallExecution.objects.filter(call_execution=failing_call).count() == 0
        )

        assert healthy_call.status == CallExecution.CallStatus.PENDING
        assert CallTranscript.objects.filter(call_execution=healthy_call).count() == 0
        assert (
            CallExecutionSnapshot.objects.filter(call_execution=healthy_call).count()
            == 1
        )
        assert (
            CreateCallExecution.objects.filter(call_execution=healthy_call).count() == 1
        )

    @patch("simulate.views.run_test._voice_sim_gate_response", return_value=None)
    def test_expired_orphan_bulk_rerun_claim_recovery_cross_mode_hosted_and_adoption(
        self,
        _mock_voice_gate,
        auth_client,
        run_test,
        test_execution,
        call_execution,
        call_execution_2,
    ):
        """Expired claims recover cleanly without blank duplicate snapshots across
        native, hosted, and eval_only modes; enforce cross-mode safety; adopt live
        workflows; and fail closed when Temporal is unreachable."""
        from simulate.services.alk_simulate_ingestion import (
            HOSTED_RUNNER_RESULT_SINK,
            RESULT_SINK_KEY,
        )
        from simulate.services.harness_run_evals import EVAL_QUEUED_KEY

        url = self.BULK_URL.format(run_test.id)
        expired_at = timezone.now() - timedelta(minutes=10)

        def plant_expired_claim(exec_status, claim_mode, wf_id):
            test_execution.status = exec_status
            test_execution.picked_up_by_executor = True
            test_execution.execution_metadata = {
                self.CLAIM_KEY: {
                    "token": f"expired-{uuid.uuid4().hex[:8]}",
                    "rerun_type": claim_mode,
                    "workflow_id": wf_id,
                    "claimed_at": expired_at.isoformat(),
                }
            }
            test_execution.save(
                update_fields=["status", "picked_up_by_executor", "execution_metadata"]
            )

        # (a) Same-mode native call_and_eval: already-reset PENDING call skips blank
        # snapshot; already-COMPLETED call gets a fresh snapshot.
        plant_expired_claim(
            TestExecution.ExecutionStatus.RUNNING,
            "call_and_eval",
            f"rerun-coord-{test_execution.id}-dead1",
        )
        call_execution.status = CallExecution.CallStatus.PENDING
        call_execution.started_at = None
        call_execution.completed_at = None
        call_execution.save(update_fields=["status", "started_at", "completed_at"])
        snap1 = CallExecutionSnapshot.objects.create(
            call_execution=call_execution,
            rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
            status=CallExecution.CallStatus.COMPLETED,
        )
        CallExecutionSnapshot.objects.filter(id=snap1.id).update(created_at=expired_at)
        CreateCallExecution.objects.create(
            call_execution=call_execution,
            phone_number_id="",
            to_number="+1234567890",
            system_prompt="stale",
            metadata={},
            voice_settings={},
        )
        snap2 = CallExecutionSnapshot.objects.create(
            call_execution=call_execution_2,
            rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
            status=CallExecution.CallStatus.COMPLETED,
        )
        CallExecutionSnapshot.objects.filter(id=snap2.id).update(created_at=expired_at)

        with (
            patch(
                "simulate.views.run_test._hosted_execution_eligible", return_value=False
            ),
            patch(
                "simulate.temporal.client.is_workflow_running",
                return_value=False,
                create=True,
            ),
            patch(
                "simulate.temporal.client.rerun_call_executions",
                return_value={"workflow_id": "wf-recovered-native", "merged": False},
            ),
        ):
            rec_native = auth_client.post(
                url,
                {
                    "rerun_type": "call_and_eval",
                    "test_execution_ids": [str(test_execution.id)],
                },
                format="json",
            )
        assert rec_native.status_code == status.HTTP_200_OK
        assert (
            CallExecutionSnapshot.objects.filter(call_execution=call_execution).count()
            == 1
        )
        assert (
            CallExecutionSnapshot.objects.filter(
                call_execution=call_execution_2
            ).count()
            == 2
        )
        assert (
            CreateCallExecution.objects.filter(call_execution=call_execution).count()
            == 1
        )

        # (b) Same-mode hosted call_and_eval: zero blank duplicate snapshot & sink set.
        CallExecutionSnapshot.objects.all().delete()
        CreateCallExecution.objects.all().delete()
        plant_expired_claim(
            TestExecution.ExecutionStatus.RUNNING,
            "call_and_eval",
            f"sim-runner-{test_execution.id}",
        )
        call_execution.status = CallExecution.CallStatus.PENDING
        call_execution.started_at = None
        call_execution.completed_at = None
        call_execution.call_metadata = {}
        call_execution.save(
            update_fields=["status", "started_at", "completed_at", "call_metadata"]
        )
        h_snap = CallExecutionSnapshot.objects.create(
            call_execution=call_execution,
            rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
            status=CallExecution.CallStatus.COMPLETED,
        )
        CallExecutionSnapshot.objects.filter(id=h_snap.id).update(created_at=expired_at)

        with (
            patch(
                "simulate.views.run_test._hosted_execution_eligible", return_value=True
            ),
            patch(
                "simulate.temporal.client.is_workflow_running",
                return_value=False,
                create=True,
            ),
            patch(
                "simulate.views.run_test._dispatch_hosted_rerun",
                return_value=f"sim-runner-{test_execution.id}",
            ),
        ):
            rec_hosted = auth_client.post(
                url,
                {
                    "rerun_type": "call_and_eval",
                    "test_execution_ids": [str(test_execution.id)],
                },
                format="json",
            )
        assert rec_hosted.status_code == status.HTTP_200_OK
        assert (
            CallExecutionSnapshot.objects.filter(call_execution=call_execution).count()
            == 1
        )
        call_execution.refresh_from_db()
        assert (
            call_execution.call_metadata.get(RESULT_SINK_KEY)
            == HOSTED_RUNNER_RESULT_SINK
        )

        # (c) Same-mode eval_only: already-cleared call skips duplicate snapshot &
        # refreshes eval_queued; already-settled call (eval_completed=True) gets new snapshot.
        CallExecutionSnapshot.objects.all().delete()
        recovery_eval_template = EvalTemplate.objects.create(
            name="Expired Claim Recovery Eval",
            config={"required_keys": ["output"], "output": "Pass/Fail"},
            organization=run_test.organization,
        )
        recovery_eval_config = SimulateEvalConfig.objects.create(
            name="Expired claim recovery config",
            eval_template=recovery_eval_template,
            run_test=run_test,
            config={},
            mapping={"output": "transcript"},
        )
        recovery_eval_key = str(recovery_eval_config.id)
        plant_expired_claim(
            TestExecution.ExecutionStatus.EVALUATING,
            "eval_only",
            f"rerun-coord-eval-{test_execution.id}-dead2",
        )
        call_execution.status = CallExecution.CallStatus.COMPLETED
        call_execution.eval_outputs = {}
        call_execution.call_metadata = {
            "eval_started": False,
            "eval_completed": False,
            EVAL_QUEUED_KEY: {recovery_eval_key: expired_at.isoformat()},
        }
        call_execution.save(update_fields=["status", "eval_outputs", "call_metadata"])
        e_snap1 = CallExecutionSnapshot.objects.create(
            call_execution=call_execution,
            rerun_type=CallExecutionSnapshot.RerunType.EVAL_ONLY,
            eval_outputs={"eval1": {"score": 0.9}},
        )
        CallExecutionSnapshot.objects.filter(id=e_snap1.id).update(
            created_at=expired_at
        )

        call_execution_2.status = CallExecution.CallStatus.COMPLETED
        call_execution_2.eval_outputs = {"eval1": {"score": 0.5}}
        call_execution_2.call_metadata = {
            "eval_started": True,
            "eval_completed": True,
        }
        call_execution_2.save(update_fields=["status", "eval_outputs", "call_metadata"])
        e_snap2 = CallExecutionSnapshot.objects.create(
            call_execution=call_execution_2,
            rerun_type=CallExecutionSnapshot.RerunType.EVAL_ONLY,
            eval_outputs={"eval1": {"score": 0.7}},
        )
        CallExecutionSnapshot.objects.filter(id=e_snap2.id).update(
            created_at=expired_at
        )

        with (
            patch(
                "simulate.views.run_test._hosted_execution_eligible", return_value=False
            ),
            patch(
                "simulate.temporal.client.is_workflow_running",
                return_value=False,
                create=True,
            ),
            patch(
                "simulate.temporal.client.rerun_call_executions",
                return_value={"workflow_id": "wf-recovered-eval", "merged": False},
            ),
        ):
            rec_eval = auth_client.post(
                url,
                {
                    "rerun_type": "eval_only",
                    "test_execution_ids": [str(test_execution.id)],
                },
                format="json",
            )
        assert rec_eval.status_code == status.HTTP_200_OK
        assert (
            CallExecutionSnapshot.objects.filter(call_execution=call_execution).count()
            == 1
        )
        assert (
            CallExecutionSnapshot.objects.filter(
                call_execution=call_execution_2
            ).count()
            == 2
        )
        call_execution.refresh_from_db()
        assert call_execution.call_metadata["eval_completed"] is False
        queued_map = call_execution.call_metadata.get(EVAL_QUEUED_KEY) or {}
        refreshed_stamp = parse_datetime(queued_map.get(recovery_eval_key, ""))
        assert refreshed_stamp is not None and refreshed_stamp > expired_at

        # (d) Cross-mode call_and_eval expired -> eval_only refused with 409.
        plant_expired_claim(
            TestExecution.ExecutionStatus.RUNNING,
            "call_and_eval",
            f"rerun-coord-{test_execution.id}-dead3",
        )
        with (
            patch(
                "simulate.views.run_test._hosted_execution_eligible", return_value=False
            ),
            patch(
                "simulate.temporal.client.is_workflow_running",
                return_value=False,
                create=True,
            ),
            patch(
                "simulate.temporal.client.rerun_call_executions"
            ) as mock_cross_refused,
        ):
            cross_refused = auth_client.post(
                url,
                {
                    "rerun_type": "eval_only",
                    "test_execution_ids": [str(test_execution.id)],
                },
                format="json",
            )
        assert cross_refused.status_code == status.HTTP_409_CONFLICT
        assert cross_refused.json()["result"] == self.PENDING_CONFLICT_MESSAGE
        mock_cross_refused.assert_not_called()

        # (e) Cross-mode eval_only expired -> call_and_eval restores eval_outputs
        # before taking full CALL_AND_EVAL snapshot.
        CallExecutionSnapshot.objects.all().delete()
        plant_expired_claim(
            TestExecution.ExecutionStatus.EVALUATING,
            "eval_only",
            f"rerun-coord-eval-{test_execution.id}-dead4",
        )
        call_execution.status = CallExecution.CallStatus.COMPLETED
        call_execution.eval_outputs = {}
        call_execution.call_metadata = {
            "base_prompt": "You are a test agent",
            "voice_settings": {"provider": "elevenlabs"},
            "call_direction": "inbound",
            "eval_started": False,
            "eval_completed": False,
        }
        call_execution.save(update_fields=["status", "eval_outputs", "call_metadata"])
        CallExecutionSnapshot.objects.create(
            call_execution=call_execution,
            rerun_type=CallExecutionSnapshot.RerunType.EVAL_ONLY,
            eval_outputs={"eval1": {"score": 0.9}},
        )
        with (
            patch(
                "simulate.views.run_test._hosted_execution_eligible", return_value=False
            ),
            patch(
                "simulate.temporal.client.is_workflow_running",
                return_value=False,
                create=True,
            ),
            patch(
                "simulate.temporal.client.rerun_call_executions",
                return_value={"workflow_id": "wf-cross-ok", "merged": False},
            ),
        ):
            cross_ok = auth_client.post(
                url,
                {
                    "rerun_type": "call_and_eval",
                    "test_execution_ids": [str(test_execution.id)],
                },
                format="json",
            )
        assert cross_ok.status_code == status.HTTP_200_OK
        full_snap = CallExecutionSnapshot.objects.get(
            call_execution=call_execution,
            rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
        )
        assert full_snap.eval_outputs == {"eval1": {"score": 0.9}}

        # (f) Live workflow on expired claim -> adopt into active_rerun_workflow_id + 409.
        live_wf_id = f"rerun-coord-{test_execution.id}-stilllive"
        plant_expired_claim(
            TestExecution.ExecutionStatus.RUNNING,
            "call_and_eval",
            live_wf_id,
        )
        with (
            patch(
                "simulate.views.run_test._hosted_execution_eligible", return_value=False
            ),
            patch(
                "simulate.temporal.client.is_workflow_running",
                return_value=True,
                create=True,
            ),
            patch(
                "simulate.temporal.client.rerun_call_executions"
            ) as mock_live_blocked,
        ):
            live_resp = auth_client.post(
                url,
                {
                    "rerun_type": "call_and_eval",
                    "test_execution_ids": [str(test_execution.id)],
                },
                format="json",
            )
        assert live_resp.status_code == status.HTTP_409_CONFLICT
        mock_live_blocked.assert_not_called()
        test_execution.refresh_from_db()
        assert (
            test_execution.execution_metadata.get("active_rerun_workflow_id")
            == live_wf_id
        )
        assert self.CLAIM_KEY not in test_execution.execution_metadata

        # (g) Temporal unreachable on expired claim -> fail closed 409.
        plant_expired_claim(
            TestExecution.ExecutionStatus.RUNNING,
            "call_and_eval",
            f"rerun-coord-{test_execution.id}-unknown",
        )
        with (
            patch(
                "simulate.views.run_test._hosted_execution_eligible", return_value=False
            ),
            patch(
                "simulate.temporal.client.is_workflow_running",
                side_effect=RuntimeError("temporal unreachable"),
                create=True,
            ),
            patch("simulate.temporal.client.rerun_call_executions") as mock_unreachable,
        ):
            unreach_resp = auth_client.post(
                url,
                {
                    "rerun_type": "call_and_eval",
                    "test_execution_ids": [str(test_execution.id)],
                },
                format="json",
            )
        assert unreach_resp.status_code == status.HTTP_409_CONFLICT
        mock_unreachable.assert_not_called()

    @pytest.mark.django_db(transaction=True)
    @patch("simulate.views.run_test._voice_sim_gate_response", return_value=None)
    @patch("simulate.views.run_test._hosted_execution_eligible", return_value=False)
    def test_finalizer_ownership_cancel_window_mixed_batch_and_rerun_calls_interactions(
        self,
        _mock_hosted,
        _mock_voice_gate,
        monkeypatch,
        auth_client,
        run_test,
        test_execution,
        call_execution,
        test_execution_2,
        call_execution_te2,
    ):
        """Stale finalizers cannot clobber a newer rerun's claim; cancel works
        during the Tx1->Tx2 window (including un-dispatched harness eval_only);
        mixed batch, select_all exclusions, terminal repository filtering, and
        CallExecutionRerunView 409/locked-save interactions all hold."""
        import asyncio
        from types import SimpleNamespace

        from simulate.temporal.activities.rerun import (
            cancel_rerun_calls,
            finalize_rerun_execution,
        )
        from simulate.temporal.activities.test_execution import finalize_test_execution
        from simulate.temporal.types.activities import FinalizeInput
        from simulate.temporal.types.rerun import (
            CancelRerunCallsInput,
            FinalizeRerunInput,
        )

        monkeypatch.setenv("DJANGO_ALLOW_ASYNC_UNSAFE", "true")
        bulk_url = self.BULK_URL.format(run_test.id)
        calls_url = self.CALLS_URL.format(test_execution.id)
        cancel_url = self.CANCEL_URL.format(test_execution.id)

        # (a) Stale finalizers from wf-old do NOT clobber wf-new's active claim.
        new_claim = {
            "token": "tok-new",
            "rerun_type": "call_and_eval",
            "workflow_id": "rerun-coord-new",
            "claimed_at": timezone.now().isoformat(),
        }
        test_execution.status = TestExecution.ExecutionStatus.RUNNING
        test_execution.picked_up_by_executor = True
        test_execution.execution_metadata = {self.CLAIM_KEY: new_claim}
        test_execution.save(
            update_fields=["status", "picked_up_by_executor", "execution_metadata"]
        )

        with (
            patch(
                "temporalio.activity.info",
                return_value=SimpleNamespace(workflow_id="rerun-coord-old"),
            ),
            patch("tfc.temporal.common.client.get_client"),
        ):
            asyncio.run(
                finalize_rerun_execution(
                    FinalizeRerunInput(test_execution_id=str(test_execution.id))
                )
            )
            asyncio.run(
                cancel_rerun_calls(
                    CancelRerunCallsInput(
                        test_execution_id=str(test_execution.id),
                        call_execution_ids=[],
                        rerun_id="old",
                        reason="stale cancel",
                    )
                )
            )
            asyncio.run(
                finalize_test_execution(
                    FinalizeInput(
                        test_execution_id=str(test_execution.id),
                        status="failed",
                        completed_calls=0,
                        failed_calls=1,
                    )
                )
            )

        test_execution.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.RUNNING
        assert test_execution.picked_up_by_executor is True
        assert test_execution.execution_metadata.get(self.CLAIM_KEY) == new_claim

        # Matching finalize_rerun_execution clears claim and unlocks next rerun.
        with patch(
            "temporalio.activity.info",
            return_value=SimpleNamespace(workflow_id="rerun-coord-new"),
        ):
            asyncio.run(
                finalize_rerun_execution(
                    FinalizeRerunInput(test_execution_id=str(test_execution.id))
                )
            )
        test_execution.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.COMPLETED
        assert test_execution.picked_up_by_executor is False
        assert self.CLAIM_KEY not in (test_execution.execution_metadata or {})
        assert "active_rerun_workflow_id" not in (
            test_execution.execution_metadata or {}
        )

        # Matching finalize_test_execution (RerunCoordinatorWorkflow._fail path)
        # clears BOTH claim and active_rerun_workflow_id.
        test_execution.status = TestExecution.ExecutionStatus.RUNNING
        test_execution.picked_up_by_executor = True
        test_execution.execution_metadata = {
            self.CLAIM_KEY: {
                "token": "tok-fail",
                "rerun_type": "call_and_eval",
                "workflow_id": "rerun-coord-fail",
                "claimed_at": timezone.now().isoformat(),
            },
            "active_rerun_workflow_id": "rerun-coord-fail",
        }
        test_execution.save(
            update_fields=["status", "picked_up_by_executor", "execution_metadata"]
        )
        with patch(
            "temporalio.activity.info",
            return_value=SimpleNamespace(workflow_id="rerun-coord-fail"),
        ):
            asyncio.run(
                finalize_test_execution(
                    FinalizeInput(
                        test_execution_id=str(test_execution.id),
                        status="failed",
                        completed_calls=0,
                        failed_calls=1,
                    )
                )
            )
        test_execution.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.FAILED
        assert test_execution.picked_up_by_executor is False
        assert self.CLAIM_KEY not in (test_execution.execution_metadata or {})
        assert "active_rerun_workflow_id" not in (
            test_execution.execution_metadata or {}
        )

        # (b1) Cancel succeeds on un-dispatched bulk_rerun_claim during harness eval_only
        # and clears the claim so it is immediately rerunnable.
        call_execution.service_provider_call_id = None
        call_execution.save(update_fields=["service_provider_call_id"])
        harness_job = self._make_hosted_job(
            test_execution, HostedHarnessJob.State.COMPLETED
        )
        test_execution.status = TestExecution.ExecutionStatus.EVALUATING
        test_execution.picked_up_by_executor = True
        test_execution.execution_metadata = {
            self.CLAIM_KEY: {
                "token": "tok-harness-stuck",
                "rerun_type": "eval_only",
                "workflow_id": f"rerun-coord-eval-{test_execution.id}-stuck",
                "claimed_at": timezone.now().isoformat(),
            }
        }
        test_execution.save(
            update_fields=["status", "picked_up_by_executor", "execution_metadata"]
        )
        with (
            override_settings(TEMPORAL_TEST_EXECUTION_ENABLED=True),
            patch(
                "simulate.views.run_test.app_settings.TEMPORAL_TEST_EXECUTION_ENABLED",
                True,
                create=True,
            ),
            patch(
                "simulate.temporal.client.cancel_hosted_harness_gateway_workflow"
            ) as mock_cancel_hosted_gw,
            patch("simulate.temporal.client.cancel_test_execution", return_value=False),
            patch(
                "simulate.temporal.client.cancel_simulation_runner_workflow",
                return_value=False,
            ),
            patch("simulate.temporal.client.cancel_workflow", return_value=False),
        ):
            cancel_harness = auth_client.post(cancel_url, {}, format="json")
        assert cancel_harness.status_code == status.HTTP_200_OK
        mock_cancel_hosted_gw.assert_not_called()
        test_execution.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.CANCELLED
        assert self.CLAIM_KEY not in (test_execution.execution_metadata or {})
        harness_job.delete()

        # (b2) Cancel arriving during Tx1->Tx2 window cancels claimed workflow_id
        # and Tx2 does NOT revert CANCELLED back to RUNNING.
        test_execution.status = TestExecution.ExecutionStatus.COMPLETED
        test_execution.execution_metadata = {}
        test_execution.save(update_fields=["status", "execution_metadata"])
        call_execution.status = CallExecution.CallStatus.COMPLETED
        call_execution.save(update_fields=["status"])
        cancelled_wf_ids = []

        def fake_cancel_wf(workflow_id, cancel_signal=None, max_retries=3):
            cancelled_wf_ids.append((workflow_id, max_retries))
            return False

        def cancel_mid_dispatch(**kwargs):
            cancel_resp = auth_client.post(cancel_url, {}, format="json")
            assert cancel_resp.status_code == status.HTTP_200_OK
            return {"workflow_id": "wf-cancelled-mid-flight", "merged": False}

        with (
            override_settings(TEMPORAL_TEST_EXECUTION_ENABLED=True),
            patch(
                "simulate.views.run_test.app_settings.TEMPORAL_TEST_EXECUTION_ENABLED",
                True,
                create=True,
            ),
            patch("simulate.temporal.client.cancel_test_execution", return_value=False),
            patch(
                "simulate.temporal.client.cancel_simulation_runner_workflow",
                return_value=False,
            ),
            patch(
                "simulate.temporal.client.cancel_workflow",
                side_effect=fake_cancel_wf,
            ),
            patch(
                "simulate.temporal.client.rerun_call_executions",
                side_effect=cancel_mid_dispatch,
            ),
        ):
            bulk_resp = auth_client.post(
                bulk_url,
                {
                    "rerun_type": "call_and_eval",
                    "test_execution_ids": [str(test_execution.id)],
                },
                format="json",
            )
        assert bulk_resp.status_code == status.HTTP_200_OK
        test_execution.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.CANCELLED
        assert self.CLAIM_KEY not in (test_execution.execution_metadata or {})
        assert any(
            wf == "wf-cancelled-mid-flight" and retries == 1
            for wf, retries in cancelled_wf_ids
        )
        assert any(str(test_execution.id) in wf for wf, _retries in cancelled_wf_ids)

        # (c) Mixed batch [E_completed, E_running] returns 200 (E_running skipped);
        # select_all excluding every execution returns 400; repository_executions
        # excludes expired-claim RUNNING rows.
        test_execution.status = TestExecution.ExecutionStatus.COMPLETED
        test_execution.execution_metadata = {}
        test_execution.save(update_fields=["status", "execution_metadata"])
        call_execution.status = CallExecution.CallStatus.COMPLETED
        call_execution.save(update_fields=["status"])
        test_execution_2.status = TestExecution.ExecutionStatus.RUNNING
        test_execution_2.save(update_fields=["status"])

        with patch(
            "simulate.temporal.client.rerun_call_executions",
            return_value={"workflow_id": "wf-mixed", "merged": False},
        ):
            mixed_resp = auth_client.post(
                bulk_url,
                {
                    "rerun_type": "eval_only",
                    "test_execution_ids": [
                        str(test_execution.id),
                        str(test_execution_2.id),
                    ],
                },
                format="json",
            )
        assert mixed_resp.status_code == status.HTTP_200_OK
        by_id = {r["test_execution_id"]: r for r in mixed_resp.json()["results"]}
        assert by_id[str(test_execution.id)]["success_count"] == 1
        assert by_id[str(test_execution_2.id)]["skipped"] is True

        all_excluded = auth_client.post(
            bulk_url,
            {
                "rerun_type": "eval_only",
                "select_all": True,
                "test_execution_ids": [
                    str(test_execution.id),
                    str(test_execution_2.id),
                ],
            },
            format="json",
        )
        assert all_excluded.status_code == status.HTTP_400_BAD_REQUEST

        # Repository harness row retained only for expired claim must NOT trigger
        # _dispatch_repository_harness_rerun.
        test_execution.status = TestExecution.ExecutionStatus.RUNNING
        test_execution.execution_metadata = {
            "harness_job_id": str(uuid.uuid4()),
            self.CLAIM_KEY: {
                "token": "tok-exp-repo",
                "rerun_type": "call_and_eval",
                "workflow_id": f"rerun-coord-{test_execution.id}-oldrepo",
                "claimed_at": (timezone.now() - timedelta(minutes=10)).isoformat(),
            },
        }
        test_execution.save(update_fields=["status", "execution_metadata"])
        with (
            patch(
                "simulate.views.run_test._dispatch_repository_harness_rerun"
            ) as mock_repo_dispatch,
            patch(
                "simulate.temporal.client.is_workflow_running",
                return_value=True,
                create=True,
            ),
        ):
            repo_resp = auth_client.post(
                bulk_url,
                {
                    "rerun_type": "call_and_eval",
                    "test_execution_ids": [str(test_execution.id)],
                },
                format="json",
            )
        assert repo_resp.status_code == status.HTTP_409_CONFLICT
        mock_repo_dispatch.assert_not_called()

        # (d1) CallExecutionRerunView returns 409 (error + code + message + result + retryable)
        # for both call_and_eval and unfinished_only while a bulk claim is active.
        test_execution.status = TestExecution.ExecutionStatus.RUNNING
        test_execution.execution_metadata = {
            self.CLAIM_KEY: {
                "token": "tok-active-bulk",
                "rerun_type": "call_and_eval",
                "workflow_id": f"rerun-coord-{test_execution.id}-active",
                "claimed_at": timezone.now().isoformat(),
            }
        }
        test_execution.save(update_fields=["status", "execution_metadata"])

        for req_body in (
            {
                "rerun_type": "call_and_eval",
                "call_execution_ids": [str(call_execution.id)],
            },
            {
                "rerun_type": "call_and_eval",
                "unfinished_only": True,
            },
        ):
            calls_resp = auth_client.post(calls_url, req_body, format="json")
            assert calls_resp.status_code == status.HTTP_409_CONFLICT
            calls_body = calls_resp.json()
            assert calls_body["error"] == self.CONFLICT_CODE
            assert calls_body["code"] == self.CONFLICT_CODE
            assert calls_body["message"] == self.CONFLICT_MESSAGE
            assert calls_body["result"] == self.CONFLICT_MESSAGE
            assert calls_body["retryable"] is True

        # (d2) CallExecutionRerunView locked post-dispatch save does NOT wipe a
        # concurrent bulk_rerun_claim written during dispatch (both modes).
        for single_mode in ("eval_only", "call_and_eval"):
            test_execution.status = TestExecution.ExecutionStatus.COMPLETED
            test_execution.execution_metadata = {}
            test_execution.save(update_fields=["status", "execution_metadata"])
            call_execution.status = CallExecution.CallStatus.COMPLETED
            call_execution.save(update_fields=["status"])
            concurrent_claim = {
                "token": f"tok-bulk-took-over-{single_mode}",
                "rerun_type": single_mode,
                "workflow_id": f"rerun-coord-{test_execution.id}-{single_mode}",
                "claimed_at": timezone.now().isoformat(),
            }
            mid_status = (
                TestExecution.ExecutionStatus.EVALUATING
                if single_mode == "eval_only"
                else TestExecution.ExecutionStatus.RUNNING
            )

            def plant_bulk_claim_mid_calls_dispatch(
                _claim=concurrent_claim,
                _status=mid_status,
                _mode=single_mode,
                **_kwargs,
            ):
                TestExecution.no_workspace_objects.filter(id=test_execution.id).update(
                    status=_status,
                    picked_up_by_executor=True,
                    execution_metadata={self.CLAIM_KEY: _claim},
                )
                return {"workflow_id": f"wf-single-{_mode}", "merged": False}

            with patch(
                "simulate.temporal.client.rerun_call_executions",
                side_effect=plant_bulk_claim_mid_calls_dispatch,
            ):
                single_resp = auth_client.post(
                    calls_url,
                    {
                        "rerun_type": single_mode,
                        "call_execution_ids": [str(call_execution.id)],
                    },
                    format="json",
                )
            assert single_resp.status_code == status.HTTP_200_OK
            test_execution.refresh_from_db()
            assert (
                test_execution.execution_metadata.get(self.CLAIM_KEY)
                == concurrent_claim
            )

    @pytest.mark.django_db(transaction=True)
    @patch("simulate.views.run_test._voice_sim_gate_response", return_value=None)
    @patch("simulate.views.run_test._hosted_execution_eligible", return_value=False)
    def test_ambiguous_timeout_live_workflow_adopts_without_async_cancel_and_stale_cancel_preserves_retry_and_completed(
        self,
        _mock_hosted,
        _mock_voice_gate,
        monkeypatch,
        auth_client,
        run_test,
        test_execution,
        call_execution,
    ):
        """An ambiguous dispatch timeout where Temporal confirms the workflow is
        running adopts it directly without sending an async cancel that would
        race rollback/retries; delayed cancel_rerun_calls checks ownership before
        mutating CallExecution/CreateCallExecution rows and never flips COMPLETED
        to CANCELLED."""
        import asyncio
        from types import SimpleNamespace

        from simulate.temporal.activities import hosted_runner
        from simulate.temporal.activities.rerun import cancel_rerun_calls
        from simulate.temporal.activities.test_execution import finalize_test_execution
        from simulate.temporal.types.activities import FinalizeInput
        from simulate.temporal.types.hosted_runner import FinalizeRunnerInput
        from simulate.temporal.types.rerun import CancelRerunCallsInput

        monkeypatch.setenv("DJANGO_ALLOW_ASYNC_UNSAFE", "true")
        url = self.BULK_URL.format(run_test.id)

        # (a) eval_only TimeoutError when workflow is live: adopt without calling
        # cancel_workflow so async cancel cannot later flip COMPLETED to CANCELLED.
        with (
            patch(
                "simulate.temporal.client.rerun_call_executions",
                side_effect=TimeoutError("rpc deadline exceeded"),
            ),
            patch(
                "simulate.temporal.client.is_workflow_running",
                return_value=True,
                create=True,
            ),
            patch(
                "simulate.temporal.client.cancel_workflow",
                return_value=True,
            ) as mock_cancel,
        ):
            resp = auth_client.post(
                url,
                {
                    "rerun_type": "eval_only",
                    "test_execution_ids": [str(test_execution.id)],
                },
                format="json",
            )
        assert resp.status_code == status.HTTP_200_OK
        mock_cancel.assert_not_called()
        test_execution.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.EVALUATING
        assert self.CLAIM_KEY not in (test_execution.execution_metadata or {})
        assert test_execution.execution_metadata.get("active_rerun_workflow_id")

        with patch("simulate.temporal.client.rerun_call_executions") as mock_retry:
            retry_resp = auth_client.post(
                url,
                {
                    "rerun_type": "eval_only",
                    "test_execution_ids": [str(test_execution.id)],
                },
                format="json",
            )
        assert retry_resp.status_code == status.HTTP_409_CONFLICT
        mock_retry.assert_not_called()

        # (b) Delayed cancel_rerun_calls from wf-old must NOT cancel wf-new's
        # newly reset PENDING CallExecution or CreateCallExecution rows.
        new_claim = {
            "token": "tok-retry-wf2",
            "rerun_type": "call_and_eval",
            "workflow_id": f"rerun-coord-{test_execution.id}-wf2",
            "claimed_at": timezone.now().isoformat(),
        }
        test_execution.status = TestExecution.ExecutionStatus.RUNNING
        test_execution.picked_up_by_executor = True
        test_execution.execution_metadata = {self.CLAIM_KEY: new_claim}
        test_execution.save(
            update_fields=["status", "picked_up_by_executor", "execution_metadata"]
        )
        call_execution.status = CallExecution.CallStatus.PENDING
        call_execution.save(update_fields=["status"])
        queue_row = CreateCallExecution.objects.create(
            call_execution=call_execution,
            phone_number_id="",
            to_number="+1234567890",
            system_prompt="retry prompt",
            metadata={},
            voice_settings={},
            status=CreateCallExecution.CallStatus.PENDING,
        )

        with (
            patch(
                "temporalio.activity.info",
                return_value=SimpleNamespace(
                    workflow_id=f"rerun-coord-{test_execution.id}-wf1"
                ),
            ),
            patch("tfc.temporal.common.client.get_client"),
        ):
            asyncio.run(
                cancel_rerun_calls(
                    CancelRerunCallsInput(
                        test_execution_id=str(test_execution.id),
                        call_execution_ids=[str(call_execution.id)],
                        rerun_id="wf1",
                        reason="delayed cancel from wf1",
                    )
                )
            )

        call_execution.refresh_from_db()
        queue_row.refresh_from_db()
        test_execution.refresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.PENDING
        assert queue_row.status == CreateCallExecution.CallStatus.PENDING
        assert test_execution.status == TestExecution.ExecutionStatus.RUNNING
        assert test_execution.execution_metadata.get(self.CLAIM_KEY) == new_claim

        # (c) Delayed cancel activities never overwrite an already-COMPLETED run.
        async def _inline(fn, /, *args, **kwargs):
            return fn(*args, **kwargs)

        monkeypatch.setattr(hosted_runner, "_run_db", _inline)
        test_execution.status = TestExecution.ExecutionStatus.COMPLETED
        test_execution.execution_metadata = {}
        test_execution.save(update_fields=["status", "execution_metadata"])

        with (
            patch(
                "temporalio.activity.info",
                return_value=SimpleNamespace(
                    workflow_id=f"rerun-coord-{test_execution.id}-old"
                ),
            ),
            patch("tfc.temporal.common.client.get_client"),
        ):
            asyncio.run(
                cancel_rerun_calls(
                    CancelRerunCallsInput(
                        test_execution_id=str(test_execution.id),
                        call_execution_ids=[],
                        rerun_id="old",
                        reason="late cancel",
                    )
                )
            )
            asyncio.run(
                finalize_test_execution(
                    FinalizeInput(
                        test_execution_id=str(test_execution.id),
                        status=TestExecution.ExecutionStatus.CANCELLED,
                        completed_calls=1,
                        failed_calls=0,
                    )
                )
            )
            asyncio.run(
                hosted_runner.finalize_hosted_execution(
                    FinalizeRunnerInput(
                        test_execution_id=str(test_execution.id),
                        job_phase="cancelled",
                    )
                )
            )

        test_execution.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.COMPLETED

    @pytest.mark.django_db(transaction=True)
    @patch("simulate.views.run_test._voice_sim_gate_response", return_value=None)
    def test_hosted_bulk_rerun_uses_unique_workflow_id_and_blocks_live_or_stale_hosted_finalizer(
        self,
        _mock_voice_gate,
        monkeypatch,
        auth_client,
        run_test,
        test_execution,
        call_execution,
    ):
        """Hosted bulk call_and_eval reruns refuse with 409 if the prior runner
        workflow is still live after rollup, dispatch under a distinct rerun
        workflow ID (not static sim-runner-{id}), and block a delayed Run 1
        finalize_hosted_execution from mutating Run 2's calls or claim."""
        import asyncio
        from types import SimpleNamespace

        from simulate.temporal.activities import hosted_runner
        from simulate.temporal.types.hosted_runner import FinalizeRunnerInput

        async def _inline(fn, /, *args, **kwargs):
            return fn(*args, **kwargs)

        monkeypatch.setattr(hosted_runner, "_run_db", _inline)
        monkeypatch.setenv("DJANGO_ALLOW_ASYNC_UNSAFE", "true")
        url = self.BULK_URL.format(run_test.id)

        # (a) Prior sim-runner-{id} still live after COMPLETED rollup -> 409 before reset.
        with (
            patch(
                "simulate.views.run_test._hosted_execution_eligible", return_value=True
            ),
            patch(
                "simulate.temporal.client.is_workflow_running",
                return_value=True,
                create=True,
            ),
            patch(
                "simulate.views.run_test._dispatch_hosted_rerun"
            ) as mock_hosted_dispatch,
        ):
            blocked = auth_client.post(
                url,
                {
                    "rerun_type": "call_and_eval",
                    "test_execution_ids": [str(test_execution.id)],
                },
                format="json",
            )
        assert blocked.status_code == status.HTTP_409_CONFLICT
        mock_hosted_dispatch.assert_not_called()
        call_execution.refresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.COMPLETED

        # (b) When prior workflow is finished, hosted bulk rerun passes a distinct
        # rerun_id to start_simulation_runner_workflow so workflow_id != sim-runner-{id}.
        captured_kwargs = {}

        def fake_start_runner(**kwargs):
            captured_kwargs.update(kwargs)
            rerun_suffix = kwargs.get("rerun_id")
            return (
                f"sim-runner-{kwargs['test_execution_id']}-{rerun_suffix}"
                if rerun_suffix
                else f"sim-runner-{kwargs['test_execution_id']}"
            )

        with (
            patch(
                "simulate.views.run_test._hosted_execution_eligible", return_value=True
            ),
            patch(
                "simulate.temporal.client.is_workflow_running",
                return_value=False,
                create=True,
            ),
            patch(
                "simulate.temporal.client.start_simulation_runner_workflow",
                side_effect=fake_start_runner,
            ),
        ):
            ok_resp = auth_client.post(
                url,
                {
                    "rerun_type": "call_and_eval",
                    "test_execution_ids": [str(test_execution.id)],
                },
                format="json",
            )
        assert ok_resp.status_code == status.HTTP_200_OK
        assert captured_kwargs.get("rerun_id")
        test_execution.refresh_from_db()
        run2_wf_id = test_execution.execution_metadata.get("active_rerun_workflow_id")
        assert (
            run2_wf_id
            == f"sim-runner-{test_execution.id}-{captured_kwargs['rerun_id']}"
        )
        assert run2_wf_id != f"sim-runner-{test_execution.id}"

        # (c) Delayed Run 1 finalize_hosted_execution (caller_workflow_id == sim-runner-{id})
        # is superseded by Run 2 and leaves Run 2's ONGOING call and metadata untouched.
        call_execution.status = CallExecution.CallStatus.ONGOING
        call_execution.save(update_fields=["status"])
        with (
            patch(
                "temporalio.activity.info",
                return_value=SimpleNamespace(
                    workflow_id=f"sim-runner-{test_execution.id}"
                ),
            ),
            patch(
                "simulate.tasks.chat_sim.monitor_test_execution_for_chat"
            ) as mock_monitor,
        ):
            asyncio.run(
                hosted_runner.finalize_hosted_execution(
                    FinalizeRunnerInput(
                        test_execution_id=str(test_execution.id),
                        job_phase="completed",
                    )
                )
            )
            asyncio.run(
                hosted_runner.finalize_hosted_execution(
                    FinalizeRunnerInput(
                        test_execution_id=str(test_execution.id),
                        job_phase="failed",
                        status_reason="late_run1_error",
                    )
                )
            )
        mock_monitor.assert_not_called()
        call_execution.refresh_from_db()
        test_execution.refresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.ONGOING
        assert test_execution.status == TestExecution.ExecutionStatus.RUNNING
        assert test_execution.picked_up_by_executor is True
        assert (
            test_execution.execution_metadata.get("active_rerun_workflow_id")
            == run2_wf_id
        )

    @patch("simulate.views.run_test._voice_sim_gate_response", return_value=None)
    def test_repository_expired_eval_claim_slow_hosted_snapshot_and_expired_claim_rerun_calls_guard(
        self,
        _mock_voice_gate,
        auth_client,
        run_test,
        test_execution,
        call_execution,
    ):
        """Repository-backed expired eval_only claim never falls through to
        SimulationRunnerWorkflow; slow hosted prepare (>60s) recovers without
        duplicate blank snapshots via prepare_started_at; CallExecutionRerunView
        refuses unrecovered expired bulk claims; initial PENDING run uses accurate
        non-rerun conflict wording."""
        bulk_url = self.BULK_URL.format(run_test.id)
        calls_url = self.CALLS_URL.format(test_execution.id)
        expired_at = timezone.now() - timedelta(minutes=10)

        # (1) Repository-backed run in EVALUATING with expired eval_only claim
        # receiving call_and_eval refuses with 409 instead of calling _dispatch_hosted_rerun.
        test_execution.status = TestExecution.ExecutionStatus.EVALUATING
        test_execution.execution_metadata = {
            "harness_job_id": str(uuid.uuid4()),
            self.CLAIM_KEY: {
                "token": "tok-repo-eval-expired",
                "rerun_type": "eval_only",
                "workflow_id": f"rerun-coord-eval-{test_execution.id}-old",
                "claimed_at": expired_at.isoformat(),
            },
        }
        test_execution.save(update_fields=["status", "execution_metadata"])
        with (
            patch(
                "simulate.views.run_test._hosted_execution_eligible", return_value=True
            ),
            patch(
                "simulate.temporal.client.is_workflow_running",
                return_value=False,
                create=True,
            ),
            patch(
                "simulate.views.run_test._dispatch_hosted_rerun"
            ) as mock_hosted_dispatch,
        ):
            repo_eval_resp = auth_client.post(
                bulk_url,
                {
                    "rerun_type": "call_and_eval",
                    "test_execution_ids": [str(test_execution.id)],
                },
                format="json",
            )
        assert repo_eval_resp.status_code == status.HTTP_409_CONFLICT
        mock_hosted_dispatch.assert_not_called()

        # (2) Slow hosted prepare (>60s between prepare_started_at and claimed_at):
        # snapshot created near prepare_started_at is still recognized on recovery.
        prepare_started = expired_at - timedelta(minutes=3)
        test_execution.status = TestExecution.ExecutionStatus.RUNNING
        test_execution.execution_metadata = {
            self.CLAIM_KEY: {
                "token": "tok-slow-hosted",
                "rerun_type": "call_and_eval",
                "workflow_id": f"sim-runner-{test_execution.id}-slow1",
                "prepare_started_at": prepare_started.isoformat(),
                "claimed_at": expired_at.isoformat(),
            }
        }
        test_execution.save(update_fields=["status", "execution_metadata"])
        call_execution.status = CallExecution.CallStatus.PENDING
        call_execution.started_at = None
        call_execution.completed_at = None
        call_execution.save(update_fields=["status", "started_at", "completed_at"])
        early_snap = CallExecutionSnapshot.objects.create(
            call_execution=call_execution,
            rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
            status=CallExecution.CallStatus.COMPLETED,
        )
        CallExecutionSnapshot.objects.filter(id=early_snap.id).update(
            created_at=prepare_started + timedelta(seconds=5)
        )
        with (
            patch(
                "simulate.views.run_test._hosted_execution_eligible", return_value=True
            ),
            patch(
                "simulate.temporal.client.is_workflow_running",
                return_value=False,
                create=True,
            ),
            patch(
                "simulate.views.run_test._dispatch_hosted_rerun",
                return_value=f"sim-runner-{test_execution.id}-rec2",
            ),
        ):
            slow_rec = auth_client.post(
                bulk_url,
                {
                    "rerun_type": "call_and_eval",
                    "test_execution_ids": [str(test_execution.id)],
                },
                format="json",
            )
        assert slow_rec.status_code == status.HTTP_200_OK
        assert (
            CallExecutionSnapshot.objects.filter(call_execution=call_execution).count()
            == 1
        )

        # (3) Expired unrecovered bulk_rerun_claim on RUNNING execution blocks
        # CallExecutionRerunView with 409 so it cannot duplicate blank snapshots.
        test_execution.status = TestExecution.ExecutionStatus.RUNNING
        test_execution.execution_metadata = {
            self.CLAIM_KEY: {
                "token": "tok-expired-unrecovered",
                "rerun_type": "call_and_eval",
                "workflow_id": f"rerun-coord-{test_execution.id}-exp",
                "claimed_at": expired_at.isoformat(),
            }
        }
        test_execution.save(update_fields=["status", "execution_metadata"])
        exp_calls_resp = auth_client.post(
            calls_url,
            {
                "rerun_type": "call_and_eval",
                "call_execution_ids": [str(call_execution.id)],
            },
            format="json",
        )
        assert exp_calls_resp.status_code == status.HTTP_409_CONFLICT
        assert exp_calls_resp.json()["error"] == self.CONFLICT_CODE

        # (4) Initial PENDING execution (no rerun markers) returns 409 with accurate wording.
        test_execution.status = TestExecution.ExecutionStatus.PENDING
        test_execution.execution_metadata = {}
        test_execution.save(update_fields=["status", "execution_metadata"])
        pending_resp = auth_client.post(
            bulk_url,
            {
                "rerun_type": "eval_only",
                "test_execution_ids": [str(test_execution.id)],
            },
            format="json",
        )
        assert pending_resp.status_code == status.HTTP_409_CONFLICT
        assert pending_resp.json()["code"] == self.CONFLICT_CODE
        assert "rerun" not in pending_resp.json()["result"].lower()
