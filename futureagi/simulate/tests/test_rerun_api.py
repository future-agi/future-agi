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


def _chat_message(call_execution):
    """One chat message as a prompt simulation stores it: no time of its own."""
    from simulate.models.chat_message import ChatMessageModel

    run_test = call_execution.test_execution.run_test
    return ChatMessageModel.objects.create(
        call_execution=call_execution,
        role=ChatMessageModel.RoleChoices.USER,
        messages=["Where is my order?"],
        content=[{"role": "user", "content": "Where is my order?"}],
        session_id=f"chat-{call_execution.id}",
        organization=run_test.organization,
        workspace=run_test.workspace,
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

    @pytest.mark.requires_ee
    @override_settings(HARNESS_PROVIDER="sandbox")
    @patch(
        "simulate.services.harness_credentials.credentials_for_rerun",
        return_value=({}, {}),
    )
    @patch("simulate.services.harness_sandbox.HarnessSandboxClient.rerun")
    def test_repository_harness_rerun_names_the_queued_execution(
        self,
        rerun_saved_job,
        _saved_credentials,
        auth_client,
        test_execution,
        call_execution,
    ):
        job_id = uuid.uuid4()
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
        queued_execution_id = str(uuid.uuid4())
        rerun_saved_job.return_value = {
            "job": {
                "job_id": str(uuid.uuid4()),
                "test_execution_id": queued_execution_id,
            },
            "status": {"stage": "queued"},
        }

        response = auth_client.post(
            self.URL_TEMPLATE.format(test_execution.id),
            {"rerun_type": "call_and_eval", "select_all": True},
            format="json",
        )

        assert response.status_code == status.HTTP_202_ACCEPTED
        assert response.json()["test_execution_id"] == queued_execution_id
        assert response.json()["test_execution_id"] != str(test_execution.id)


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

    @override_settings(HARNESS_PROVIDER="sandbox")
    @patch("simulate.views.run_test._voice_sim_gate_response", return_value=None)
    @patch(
        "simulate.services.harness_credentials.credentials_for_rerun",
        return_value=({}, {}),
    )
    @patch("simulate.services.harness_sandbox.HarnessSandboxClient.rerun")
    def test_run_again_returns_the_queued_execution_not_the_finished_one(
        self,
        rerun_saved_job,
        _saved_credentials,
        _voice_gate,
        auth_client,
        run_test,
        test_execution,
        scenario,
    ):
        run_test.agent_definition.agent_type = AgentDefinition.AgentTypeChoices.TEXT
        run_test.agent_definition.save(update_fields=["agent_type"])
        test_execution.execution_metadata = {"harness_job_id": str(uuid.uuid4())}
        test_execution.scenario_ids = [str(scenario.id)]
        test_execution.save(update_fields=["execution_metadata", "scenario_ids"])
        queued_execution_id = str(uuid.uuid4())
        rerun_saved_job.return_value = {
            "job": {
                "job_id": str(uuid.uuid4()),
                "test_execution_id": queued_execution_id,
            },
            "status": {"stage": "queued"},
        }

        response = auth_client.post(
            f"/simulate/run-tests/{run_test.id}/execute/",
            {"scenario_ids": [str(scenario.id)]},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["execution_id"] == queued_execution_id
        assert response.json()["execution_id"] != str(test_execution.id)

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

    @override_settings(HARNESS_PROVIDER="sandbox")
    @patch("simulate.views.run_test._voice_sim_gate_response", return_value=None)
    @patch(
        "simulate.services.harness_credentials.credentials_for_rerun",
        return_value=({}, {}),
    )
    @patch("simulate.services.harness_sandbox.HarnessSandboxClient.rerun")
    def test_grid_rerun_names_the_queued_execution(
        self,
        rerun_saved_job,
        _saved_credentials,
        _voice_gate,
        auth_client,
        run_test,
        test_execution,
        call_execution,
    ):
        run_test.agent_definition.agent_type = AgentDefinition.AgentTypeChoices.TEXT
        run_test.agent_definition.save(update_fields=["agent_type"])
        test_execution.execution_metadata = {"harness_job_id": str(uuid.uuid4())}
        test_execution.save(update_fields=["execution_metadata"])
        queued_execution_id = str(uuid.uuid4())
        rerun_saved_job.return_value = {
            "job": {
                "job_id": str(uuid.uuid4()),
                "test_execution_id": queued_execution_id,
            },
            "status": {"stage": "queued"},
        }

        response = auth_client.post(
            self.URL_TEMPLATE.format(run_test.id),
            {
                "rerun_type": "call_and_eval",
                "test_execution_ids": [str(test_execution.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        [result] = response.json()["results"]
        assert result["test_execution_id"] == queued_execution_id
        assert result["successful_reruns"] == [str(test_execution.id)]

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

        def snapshot_then_written(call, **kwargs):
            # A worker read lands on the row after the rerun loaded it.
            CallExecution.objects.filter(id=call.id).update(
                call_metadata={**(call.call_metadata or {}), "written_meanwhile": True}
            )
            return snapshot_of(call, **kwargs)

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
    def test_a_prompt_simulation_call_rerun_is_refused_and_keeps_its_chats(
        self, mock_rerun, auth_client, run_test, test_execution, call_execution
    ):
        from simulate.models.chat_message import ChatMessageModel

        # A prompt simulation, as its create view stores it, has no agent definition.
        RunTest.objects.filter(id=run_test.id).update(
            source_type=RunTest.SourceTypes.PROMPT, agent_definition=None
        )
        TestExecution.objects.filter(id=test_execution.id).update(agent_definition=None)
        message = _chat_message(call_execution)

        response = auth_client.post(
            self.URL_TEMPLATE.format(run_test.id),
            {
                "rerun_type": "call_and_eval",
                "test_execution_ids": [str(test_execution.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["message"] == (
            "Prompt simulations cannot be re-run from here. Start a new run instead."
        )
        mock_rerun.assert_not_called()
        assert ChatMessageModel.objects.filter(id=message.id).exists()
        assert CallExecutionSnapshot.objects.count() == 0
        assert CreateCallExecution.objects.count() == 0
        call_execution.refresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.COMPLETED
        assert call_execution.eval_outputs == {"eval1": {"score": 0.9}}

    def test_a_call_that_cannot_be_queued_again_keeps_its_messages_and_result(
        self, call_execution, call_execution_2
    ):
        from simulate.models.chat_message import ChatMessageModel
        from simulate.views.run_test import TestExecutionRerunView

        for call in (call_execution, call_execution_2):
            _chat_message(call)

        def queue_again(call):
            if call.id == call_execution.id:
                raise ValueError("cannot be queued")

        with patch(
            "simulate.views.run_test._create_rerun_call_execution",
            side_effect=queue_again,
        ):
            view = TestExecutionRerunView()
            done, failed = view._prepare_call_executions_for_rerun_bulk(
                CallExecution.objects.filter(
                    id__in=[call_execution.id, call_execution_2.id]
                ),
                "call_and_eval",
            )

        assert done == [str(call_execution_2.id)]
        assert failed == [
            {"call_execution_id": str(call_execution.id), "error": "cannot be queued"}
        ]
        call_execution.refresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.COMPLETED
        assert call_execution.eval_outputs == {"eval1": {"score": 0.9}}
        assert ChatMessageModel.objects.filter(call_execution=call_execution).exists()
        assert not CallExecutionSnapshot.objects.filter(
            call_execution=call_execution
        ).exists()
        # The other call of the same request is reset for its new attempt.
        call_execution_2.refresh_from_db()
        assert call_execution_2.status == CallExecution.CallStatus.PENDING
        assert not ChatMessageModel.objects.filter(
            call_execution=call_execution_2
        ).exists()
        assert CallExecutionSnapshot.objects.filter(
            call_execution=call_execution_2
        ).exists()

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

    @patch("simulate.temporal.client.cancel_hosted_harness_gateway_workflow")
    @patch("simulate.views.run_test.TestExecutor")
    def test_cancel_stops_a_running_hosted_harness_run(
        self, mock_test_executor, mock_cancel_gateway, auth_client, test_execution
    ):
        job = self._hosted_job_for(test_execution, HostedHarnessJob.State.RUNNING)
        test_execution.status = TestExecution.ExecutionStatus.RUNNING
        test_execution.save(update_fields=["status"])

        response = auth_client.post(
            f"/simulate/test-executions/{test_execution.id}/cancel/",
            {},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        mock_cancel_gateway.assert_called_once_with(str(job.id))
        mock_test_executor.assert_not_called()
        test_execution.refresh_from_db()
        job.refresh_from_db()
        assert job.cancel_requested_at is not None
        assert test_execution.status == TestExecution.ExecutionStatus.CANCELLING
        assert job.state == HostedHarnessJob.State.CLEANING_UP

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

        manager = (
            failing_write.all_objects
            if failing_write is TestExecution
            else failing_write.objects
        )
        with patch.object(
            manager,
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
    snapshot = CallExecutionSnapshot.objects.create(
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
                [str(call_execution.id)],
                "temporal dispatch timed out",
                snapshot_ids={str(call_execution.id): snapshot.id},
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
# Overlapping eval-only reruns: refusal under lock, owner claim, own-snapshot restore
# ============================================================================

_EVAL_ALREADY_RUNNING = "Grading is already running on this run."


def _threaded_post(user, workspace, url, body):
    """Send an authenticated POST from a worker thread with its own DB connection."""
    from django.db import connection
    from rest_framework.test import APIClient

    from tfc.middleware.workspace_context import clear_workspace_context

    client = APIClient()
    client.force_authenticate(user=user)
    clear_workspace_context()
    try:
        return client.post(
            url,
            body,
            format="json",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
            HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        )
    finally:
        clear_workspace_context()
        connection.close()


@pytest.mark.parametrize("route", ["chosen-calls", "whole-runs"])
def test_overlapping_eval_only_rerun_while_evaluating_is_refused_with_409(
    route, auth_client, run_test, test_execution, call_execution
):
    test_execution.status = TestExecution.ExecutionStatus.EVALUATING
    test_execution.save(update_fields=["status"])

    url, body = _eval_only_rerun_of(route, run_test, test_execution, call_execution)
    with patch("simulate.temporal.client.rerun_call_executions") as mock_rerun:
        response = auth_client.post(url, body, format="json")

    assert response.status_code == status.HTTP_409_CONFLICT
    assert _EVAL_ALREADY_RUNNING in response.content.decode()
    assert CallExecutionSnapshot.objects.count() == 0
    mock_rerun.assert_not_called()
    call_execution.refresh_from_db()
    assert call_execution.eval_outputs == {"eval1": {"score": 0.9}}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("route", ["chosen-calls", "whole-runs"])
def test_overlapping_eval_only_reruns_race_keeps_original_verdicts_on_dispatch_failure(
    route, auth_client, user, workspace, run_test, test_execution, call_execution
):
    import threading

    harness = {"source": "harness", "score": 1.0, "output": "sub-goal met"}
    original = {"eval1": {"score": 0.9}, "h1": harness}
    call_execution.eval_outputs = dict(original)
    call_execution.save(update_fields=["eval_outputs"])

    url, body = _eval_only_rerun_of(route, run_test, test_execution, call_execution)
    r1_in_dispatch = threading.Event()
    release_r1 = threading.Event()
    calls_seen = 0
    lock = threading.Lock()
    r1_box = []
    r2_box = []

    def dispatch_side_effect(**_kwargs):
        nonlocal calls_seen
        with lock:
            calls_seen += 1
            attempt = calls_seen
        if attempt == 1:
            r1_in_dispatch.set()
            assert release_r1.wait(timeout=30)
            raise TimeoutError("temporal dispatch timed out")
        return {"workflow_id": "wf-unexpected", "merged": False}

    def run_r1():
        r1_box.append(_threaded_post(user, workspace, url, body))

    def run_r2():
        r2_box.append(_threaded_post(user, workspace, url, body))

    with patch(
        "simulate.temporal.client.rerun_call_executions",
        side_effect=dispatch_side_effect,
    ):
        t1 = threading.Thread(target=run_r1)
        t1.start()
        assert r1_in_dispatch.wait(timeout=30)

        t2 = threading.Thread(target=run_r2)
        t2.start()
        t2.join(timeout=30)
        assert not t2.is_alive()

        release_r1.set()
        t1.join(timeout=30)
        assert not t1.is_alive()

    assert len(r2_box) == 1
    assert r2_box[0].status_code == status.HTTP_409_CONFLICT
    assert _EVAL_ALREADY_RUNNING in r2_box[0].content.decode()
    assert len(r1_box) == 1
    assert r1_box[0].status_code == status.HTTP_200_OK
    assert calls_seen == 1
    assert (
        CallExecutionSnapshot.objects.filter(call_execution=call_execution).count() == 1
    )
    call_execution.refresh_from_db()
    assert call_execution.eval_outputs == original
    test_execution.refresh_from_db()
    assert test_execution.status == TestExecution.ExecutionStatus.COMPLETED
    assert "eval_only_rerun_claim" not in (test_execution.execution_metadata or {})


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("route", ["chosen-calls", "whole-runs"])
def test_tight_race_two_eval_only_reruns_blocking_on_execution_lock_only_one_claims(
    route, auth_client, user, workspace, run_test, test_execution, call_execution
):
    import threading

    from django.db import connection, transaction

    url, body = _eval_only_rerun_of(route, run_test, test_execution, call_execution)
    holding = threading.Event()
    release = threading.Event()
    t2_done = threading.Event()
    r2_box = []

    def lock_holder():
        try:
            with transaction.atomic():
                locked = TestExecution.objects.select_for_update().get(
                    id=test_execution.id
                )
                holding.set()
                assert release.wait(timeout=30)
                locked.status = TestExecution.ExecutionStatus.EVALUATING
                locked.save(update_fields=["status"])
        finally:
            connection.close()

    def competing_rerun():
        try:
            r2_box.append(_threaded_post(user, workspace, url, body))
        finally:
            t2_done.set()

    with patch(
        "simulate.temporal.client.rerun_call_executions",
        return_value={"workflow_id": "wf-should-not-run", "merged": False},
    ) as mock_rerun:
        t1 = threading.Thread(target=lock_holder)
        t1.start()
        assert holding.wait(timeout=30)

        t2 = threading.Thread(target=competing_rerun)
        t2.start()
        assert not t2_done.wait(timeout=1.5)
        assert CallExecutionSnapshot.objects.count() == 0
        assert mock_rerun.call_count == 0

        release.set()
        t1.join(timeout=30)
        assert not t1.is_alive()
        t2.join(timeout=30)
        assert not t2.is_alive()

    assert t2_done.is_set()
    assert len(r2_box) == 1
    assert r2_box[0].status_code == status.HTTP_409_CONFLICT
    assert _EVAL_ALREADY_RUNNING in r2_box[0].content.decode()
    assert CallExecutionSnapshot.objects.count() == 0
    assert mock_rerun.call_count == 0


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "first_route, second_route",
    [("chosen-calls", "whole-runs"), ("whole-runs", "chosen-calls")],
)
def test_cross_route_eval_only_rerun_overlap_is_refused_with_409(
    first_route,
    second_route,
    auth_client,
    user,
    workspace,
    run_test,
    test_execution,
    call_execution,
):
    import threading

    first_url, first_body = _eval_only_rerun_of(
        first_route, run_test, test_execution, call_execution
    )
    second_url, second_body = _eval_only_rerun_of(
        second_route, run_test, test_execution, call_execution
    )
    calls_seen = 0
    second_box = []

    def dispatch_side_effect(**_kwargs):
        nonlocal calls_seen
        calls_seen += 1
        if calls_seen == 1:
            t2 = threading.Thread(
                target=lambda: second_box.append(
                    _threaded_post(user, workspace, second_url, second_body)
                )
            )
            t2.start()
            t2.join(timeout=30)
            assert not t2.is_alive()
            raise TimeoutError("temporal dispatch timed out")
        return {"workflow_id": "wf-unexpected", "merged": False}

    with patch(
        "simulate.temporal.client.rerun_call_executions",
        side_effect=dispatch_side_effect,
    ):
        first_response = auth_client.post(first_url, first_body, format="json")

    assert len(second_box) == 1
    assert second_box[0].status_code == status.HTTP_409_CONFLICT
    assert _EVAL_ALREADY_RUNNING in second_box[0].content.decode()
    assert first_response.status_code == status.HTTP_200_OK
    assert calls_seen == 1
    call_execution.refresh_from_db()
    assert call_execution.eval_outputs == {"eval1": {"score": 0.9}}
    test_execution.refresh_from_db()
    assert test_execution.status == TestExecution.ExecutionStatus.COMPLETED


@pytest.mark.parametrize("route", ["chosen-calls", "whole-runs"])
def test_restore_uses_its_own_snapshot_even_if_a_newer_harness_only_snapshot_exists(
    route, auth_client, run_test, test_execution, call_execution
):
    harness = {"source": "harness", "score": 1.0, "output": "sub-goal met"}
    original = {"eval1": {"score": 0.9}, "h1": harness}
    call_execution.eval_outputs = dict(original)
    call_execution.save(update_fields=["eval_outputs"])

    def stray_snapshot_then_fail(**_kwargs):
        CallExecutionSnapshot.objects.create(
            call_execution=call_execution,
            rerun_type=CallExecutionSnapshot.RerunType.EVAL_ONLY,
            eval_outputs={"h1": harness},
        )
        raise TimeoutError("temporal dispatch timed out")

    url, body = _eval_only_rerun_of(route, run_test, test_execution, call_execution)
    with patch(
        "simulate.temporal.client.rerun_call_executions",
        side_effect=stray_snapshot_then_fail,
    ):
        response = auth_client.post(url, body, format="json")

    assert response.status_code == status.HTTP_200_OK
    call_execution.refresh_from_db()
    assert call_execution.eval_outputs == original


def test_bulk_eval_only_rerun_skips_conflicts_preserves_errors_and_handles_transitions(
    auth_client,
    run_test,
    test_execution,
    call_execution,
    test_execution_2,
    call_execution_te2,
    simulator_agent,
    agent_definition,
):
    url = f"/simulate/run-tests/{run_test.id}/rerun-test-executions/"

    # (a) Mixed [E1=COMPLETED, E2=EVALUATING]: E1 dispatches, E2 skipped with zero writes.
    test_execution_2.status = TestExecution.ExecutionStatus.EVALUATING
    test_execution_2.save(update_fields=["status"])
    with patch(
        "simulate.temporal.client.rerun_call_executions",
        return_value={"workflow_id": "wf-e1", "merged": False},
    ) as mock_rerun:
        resp_a = auth_client.post(
            url,
            {
                "rerun_type": "eval_only",
                "test_execution_ids": [
                    str(test_execution.id),
                    str(test_execution_2.id),
                ],
            },
            format="json",
        )
    assert resp_a.status_code == status.HTTP_200_OK
    data_a = resp_a.json()
    by_id_a = {r["test_execution_id"]: r for r in data_a["results"]}
    assert by_id_a[str(test_execution.id)]["success_count"] == 1
    assert by_id_a[str(test_execution_2.id)]["skipped"] is True
    assert by_id_a[str(test_execution_2.id)]["reason"] == _EVAL_ALREADY_RUNNING
    assert mock_rerun.call_count == 1
    assert (
        CallExecutionSnapshot.objects.filter(call_execution=call_execution_te2).count()
        == 0
    )

    # Reset E1 back to COMPLETED for (b) dispatch_failed + EVALUATING and staging-failed + EVALUATING.
    test_execution.status = TestExecution.ExecutionStatus.COMPLETED
    test_execution.execution_metadata = {}
    test_execution.save(update_fields=["status", "execution_metadata"])
    call_execution.eval_outputs = {"eval1": {"score": 0.9}}
    call_execution.save(update_fields=["eval_outputs"])

    with patch(
        "simulate.temporal.client.rerun_call_executions",
        side_effect=TimeoutError("temporal down"),
    ):
        resp_b1 = auth_client.post(
            url,
            {
                "rerun_type": "eval_only",
                "test_execution_ids": [
                    str(test_execution.id),
                    str(test_execution_2.id),
                ],
            },
            format="json",
        )
    assert resp_b1.status_code == status.HTTP_200_OK
    by_id_b1 = {r["test_execution_id"]: r for r in resp_b1.json()["results"]}
    assert by_id_b1[str(test_execution.id)]["dispatch_error"] == "temporal down"
    assert by_id_b1[str(test_execution_2.id)]["skipped"] is True

    with (
        patch(
            "simulate.services.call_rerun.eval_snapshot",
            side_effect=ValueError("unreadable evals"),
        ),
        patch("simulate.temporal.client.rerun_call_executions") as mock_rerun_b2,
    ):
        resp_b2 = auth_client.post(
            url,
            {
                "rerun_type": "eval_only",
                "test_execution_ids": [
                    str(test_execution.id),
                    str(test_execution_2.id),
                ],
            },
            format="json",
        )
    assert resp_b2.status_code == status.HTTP_200_OK
    by_id_b2 = {r["test_execution_id"]: r for r in resp_b2.json()["results"]}
    assert len(by_id_b2[str(test_execution.id)]["failed_reruns"]) == 1
    assert by_id_b2[str(test_execution_2.id)]["skipped"] is True
    mock_rerun_b2.assert_not_called()

    # (c) All-EVALUATING (explicit-ids, select-all, and [0-calls, EVALUATING]) -> 409 Conflict.
    empty_exec = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=0,
        total_calls=0,
        simulator_agent=simulator_agent,
        agent_definition=agent_definition,
    )
    test_execution.status = TestExecution.ExecutionStatus.EVALUATING
    test_execution.save(update_fields=["status"])
    snaps_before_c = CallExecutionSnapshot.objects.count()
    with patch("simulate.temporal.client.rerun_call_executions") as mock_rerun_c:
        resp_c_explicit = auth_client.post(
            url,
            {
                "rerun_type": "eval_only",
                "test_execution_ids": [
                    str(test_execution.id),
                    str(test_execution_2.id),
                ],
            },
            format="json",
        )
        resp_c_select_all = auth_client.post(
            url,
            {"rerun_type": "eval_only", "select_all": True},
            format="json",
        )
        resp_c_empty_and_eval = auth_client.post(
            url,
            {
                "rerun_type": "eval_only",
                "test_execution_ids": [str(empty_exec.id), str(test_execution_2.id)],
            },
            format="json",
        )
    assert resp_c_explicit.status_code == status.HTTP_409_CONFLICT
    assert resp_c_select_all.status_code == status.HTTP_409_CONFLICT
    assert resp_c_empty_and_eval.status_code == status.HTTP_409_CONFLICT
    assert _EVAL_ALREADY_RUNNING in resp_c_explicit.content.decode()
    assert CallExecutionSnapshot.objects.count() == snaps_before_c
    mock_rerun_c.assert_not_called()

    # (d) Run transitioning COMPLETED -> RUNNING or deleted before per-run lock is skipped.
    from simulate.services import hosted_runner

    real_resolve = hosted_runner.resolve_run_agent_version
    e_running_transition = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=1,
        simulator_agent=simulator_agent,
        agent_definition=agent_definition,
    )
    e_deleted_transition = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=1,
        simulator_agent=simulator_agent,
        agent_definition=agent_definition,
    )
    test_execution.status = TestExecution.ExecutionStatus.COMPLETED
    test_execution.save(update_fields=["status"])

    def mutate_before_prepare(rt, execution, *args, **kwargs):
        if execution.id == e_running_transition.id:
            TestExecution.objects.filter(id=execution.id).update(
                status=TestExecution.ExecutionStatus.RUNNING
            )
        elif execution.id == e_deleted_transition.id:
            TestExecution.objects.filter(id=execution.id).delete()
        return real_resolve(rt, execution, *args, **kwargs)

    with (
        patch(
            "simulate.services.hosted_runner.resolve_run_agent_version",
            side_effect=mutate_before_prepare,
        ),
        patch(
            "simulate.temporal.client.rerun_call_executions",
            return_value={"workflow_id": "wf-after-transition", "merged": False},
        ) as mock_rerun_d,
    ):
        resp_d = auth_client.post(
            url,
            {
                "rerun_type": "eval_only",
                "test_execution_ids": [
                    str(e_running_transition.id),
                    str(e_deleted_transition.id),
                    str(test_execution.id),
                ],
            },
            format="json",
        )
    assert resp_d.status_code == status.HTTP_200_OK
    by_id_d = {r["test_execution_id"]: r for r in resp_d.json()["results"]}
    assert by_id_d[str(e_running_transition.id)]["skipped"] is True
    assert by_id_d[str(e_deleted_transition.id)]["skipped"] is True
    assert by_id_d[str(test_execution.id)]["success_count"] == 1
    mock_rerun_d.assert_called_once()


def test_call_rerun_eval_only_on_running_keeps_status_running_and_refuses_overlap(
    auth_client, test_execution, call_execution
):
    test_execution.status = TestExecution.ExecutionStatus.RUNNING
    test_execution.save(update_fields=["status"])
    url = f"/simulate/test-executions/{test_execution.id}/rerun-calls/"
    body = {"rerun_type": "eval_only", "call_execution_ids": [str(call_execution.id)]}
    in_flight_responses = []
    calls_seen = 0

    def dispatch_first(**_kwargs):
        nonlocal calls_seen
        calls_seen += 1
        if calls_seen == 1:
            in_flight_responses.append(auth_client.post(url, body, format="json"))
        return {"workflow_id": "wf-running-1", "merged": False}

    with patch(
        "simulate.temporal.client.rerun_call_executions",
        side_effect=dispatch_first,
    ) as mock_rerun:
        first = auth_client.post(url, body, format="json")
        second = auth_client.post(url, body, format="json")

    assert first.status_code == status.HTTP_200_OK
    assert len(in_flight_responses) == 1
    assert in_flight_responses[0].status_code == status.HTTP_409_CONFLICT
    assert second.status_code == status.HTTP_409_CONFLICT
    assert _EVAL_ALREADY_RUNNING in second.content.decode()
    assert mock_rerun.call_count == 1
    test_execution.refresh_from_db()
    assert test_execution.status == TestExecution.ExecutionStatus.RUNNING
    assert (
        test_execution.execution_metadata.get("active_rerun_workflow_id")
        == "wf-running-1"
    )
    assert "eval_only_rerun_claim" not in test_execution.execution_metadata

    # Rollback on RUNNING preserves RUNNING status and clears claim.
    test_execution.execution_metadata = {}
    test_execution.save(update_fields=["execution_metadata"])
    call_execution.eval_outputs = {"eval1": {"score": 0.9}}
    call_execution.save(update_fields=["eval_outputs"])
    with patch(
        "simulate.temporal.client.rerun_call_executions",
        side_effect=TimeoutError("temporal down"),
    ):
        failed = auth_client.post(url, body, format="json")
    assert failed.status_code == status.HTTP_200_OK
    test_execution.refresh_from_db()
    assert test_execution.status == TestExecution.ExecutionStatus.RUNNING
    assert "eval_only_rerun_claim" not in test_execution.execution_metadata
    call_execution.refresh_from_db()
    assert call_execution.eval_outputs == {"eval1": {"score": 0.9}}


def test_cancel_during_dispatch_and_superseded_claim_cancel_w1_and_restore_r1_slots(
    auth_client, test_execution, call_execution
):
    url = f"/simulate/test-executions/{test_execution.id}/rerun-calls/"
    body_a = {
        "rerun_type": "eval_only",
        "call_execution_ids": [str(call_execution.id)],
    }

    # (a) Stop/Cancel + overlapping R2 arrive during R1 dispatch.
    r2_responses = []
    calls_seen_a = 0

    def cancel_and_overlap_during_dispatch(**_kwargs):
        nonlocal calls_seen_a
        calls_seen_a += 1
        if calls_seen_a == 1:
            TestExecution.objects.filter(id=test_execution.id).update(
                status=TestExecution.ExecutionStatus.CANCELLED
            )
            r2_responses.append(auth_client.post(url, body_a, format="json"))
        return {
            "workflow_id": "wf-cancelled-during-rpc",
            "rerun_id": "1001",
            "merged": False,
        }

    with (
        patch(
            "simulate.temporal.client.rerun_call_executions",
            side_effect=cancel_and_overlap_during_dispatch,
        ),
        patch(
            "simulate.temporal.client.terminate_eval_only_rerun_workflow",
            return_value=True,
        ) as mock_terminate,
        patch("simulate.temporal.client.cancel_workflow") as mock_cancel,
    ):
        r1 = auth_client.post(url, body_a, format="json")

    assert r1.status_code == status.HTTP_200_OK
    r1_data = r1.json()
    assert r1_data["dispatch_error"] == "cancelled before dispatch was recorded"
    assert "can be retried" in r1_data["message"]
    assert r1_data["successful_reruns"] == []
    assert [f["call_execution_id"] for f in r1_data["failed_reruns"]] == [
        str(call_execution.id)
    ]
    assert len(r2_responses) == 1
    assert r2_responses[0].status_code == status.HTTP_409_CONFLICT
    test_execution.refresh_from_db()
    assert test_execution.status == TestExecution.ExecutionStatus.CANCELLED
    assert "eval_only_rerun_claim" not in (test_execution.execution_metadata or {})
    assert "active_rerun_workflow_id" not in (test_execution.execution_metadata or {})
    mock_terminate.assert_called_once_with(
        "wf-cancelled-during-rpc",
        call_execution_ids=[str(call_execution.id)],
        rerun_id="1001",
        reason="cancelled before dispatch was recorded",
    )
    mock_cancel.assert_not_called()
    call_execution.refresh_from_db()
    assert call_execution.eval_outputs == {"eval1": {"score": 0.9}}
    assert call_execution.call_metadata["eval_started"] is True
    assert call_execution.call_metadata["eval_completed"] is True
    assert (
        call_execution.call_metadata["rerun_dispatch_failed"]
        == "cancelled before dispatch was recorded"
    )

    # (b) Claim erased/superseded before Tx2: cancel W1 and restore Call A from R1 snapshot.
    test_execution.status = TestExecution.ExecutionStatus.COMPLETED
    test_execution.execution_metadata = {}
    test_execution.save(update_fields=["status", "execution_metadata"])
    call_execution.eval_outputs = {"eval1": {"score": 0.9}}
    call_execution.save(update_fields=["eval_outputs"])

    def supersede_claim_during_dispatch(**_kwargs):
        TestExecution.objects.filter(id=test_execution.id).update(
            status=TestExecution.ExecutionStatus.RUNNING,
            execution_metadata={"active_rerun_workflow_id": "wf-new-owner"},
        )
        return {"workflow_id": "wf-superseded-1", "rerun_id": "1002", "merged": False}

    with (
        patch(
            "simulate.temporal.client.rerun_call_executions",
            side_effect=supersede_claim_during_dispatch,
        ),
        patch(
            "simulate.temporal.client.terminate_eval_only_rerun_workflow",
            return_value=True,
        ) as mock_terminate_b,
    ):
        r1_superseded = auth_client.post(url, body_a, format="json")

    assert r1_superseded.status_code == status.HTTP_200_OK
    r1_sup_data = r1_superseded.json()
    assert r1_sup_data["dispatch_error"] == "superseded before dispatch was recorded"
    assert "can be retried" in r1_sup_data["message"]
    assert r1_sup_data["successful_reruns"] == []
    assert [f["call_execution_id"] for f in r1_sup_data["failed_reruns"]] == [
        str(call_execution.id)
    ]
    test_execution.refresh_from_db()
    assert test_execution.status == TestExecution.ExecutionStatus.RUNNING
    assert test_execution.execution_metadata == {
        "active_rerun_workflow_id": "wf-new-owner"
    }
    mock_terminate_b.assert_called_once_with(
        "wf-superseded-1",
        call_execution_ids=[str(call_execution.id)],
        rerun_id="1002",
        reason="superseded before dispatch was recorded",
    )
    call_execution.refresh_from_db()
    assert call_execution.eval_outputs == {"eval1": {"score": 0.9}}
    assert (
        call_execution.call_metadata["rerun_dispatch_failed"]
        == "superseded before dispatch was recorded"
    )

    # Rollback when claim is superseded leaves TestExecution untouched and restores Call A.
    test_execution.status = TestExecution.ExecutionStatus.COMPLETED
    test_execution.execution_metadata = {}
    test_execution.save(update_fields=["status", "execution_metadata"])
    call_execution.eval_outputs = {"eval1": {"score": 0.9}}
    call_execution.save(update_fields=["eval_outputs"])

    def supersede_then_fail_dispatch(**_kwargs):
        TestExecution.objects.filter(id=test_execution.id).update(
            status=TestExecution.ExecutionStatus.EVALUATING,
            execution_metadata={"active_rerun_workflow_id": "wf-r2-owner"},
        )
        raise TimeoutError("dispatch timed out")

    with patch(
        "simulate.temporal.client.rerun_call_executions",
        side_effect=supersede_then_fail_dispatch,
    ):
        r1_rb = auth_client.post(url, body_a, format="json")

    assert r1_rb.status_code == status.HTTP_200_OK
    test_execution.refresh_from_db()
    assert test_execution.status == TestExecution.ExecutionStatus.EVALUATING
    assert test_execution.execution_metadata == {
        "active_rerun_workflow_id": "wf-r2-owner"
    }
    call_execution.refresh_from_db()
    assert call_execution.eval_outputs == {"eval1": {"score": 0.9}}

    # (c) Error inside terminate_eval_only_rerun_workflow is logged and never returns 500.
    test_execution.status = TestExecution.ExecutionStatus.COMPLETED
    test_execution.execution_metadata = {}
    test_execution.save(update_fields=["status", "execution_metadata"])
    call_execution.eval_outputs = {"eval1": {"score": 0.9}}
    call_execution.save(update_fields=["eval_outputs"])

    def cancel_during_rpc_with_cancel_error(**_kwargs):
        TestExecution.objects.filter(id=test_execution.id).update(
            status=TestExecution.ExecutionStatus.CANCELLED
        )
        return {"workflow_id": "wf-cancel-err", "merged": False}

    with (
        patch(
            "simulate.temporal.client.rerun_call_executions",
            side_effect=cancel_during_rpc_with_cancel_error,
        ),
        patch(
            "simulate.temporal.client.terminate_eval_only_rerun_workflow",
            side_effect=RuntimeError("temporal unavailable"),
        ),
    ):
        r1_c = auth_client.post(url, body_a, format="json")
    assert r1_c.status_code == status.HTTP_200_OK
    assert r1_c.json()["dispatch_error"] == "cancelled before dispatch was recorded"
    call_execution.refresh_from_db()
    assert call_execution.eval_outputs == {"eval1": {"score": 0.9}}


@pytest.mark.parametrize("driver", ["psycopg3", "psycopg2"])
def test_eval_only_rerun_deadlock_retries_once_and_maps_persistent_deadlock_to_409(
    driver, auth_client, test_execution, call_execution
):
    import psycopg.errors

    url = f"/simulate/test-executions/{test_execution.id}/rerun-calls/"
    body = {"rerun_type": "eval_only", "call_execution_ids": [str(call_execution.id)]}

    class _Psycopg2Deadlock(Exception):
        pgcode = "40P01"

    def make_deadlock():
        exc = OperationalError("deadlock detected")
        exc.__cause__ = (
            psycopg.errors.DeadlockDetected("deadlock detected")
            if driver == "psycopg3"
            else _Psycopg2Deadlock("deadlock detected")
        )
        return exc

    real_select_for_update = CallExecution.objects.select_for_update
    attempts = 0

    def fail_once_then_succeed(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise make_deadlock()
        return real_select_for_update(*args, **kwargs)

    with (
        patch.object(
            CallExecution.objects,
            "select_for_update",
            side_effect=fail_once_then_succeed,
        ),
        patch("time.sleep") as mock_sleep,
        patch(
            "simulate.temporal.client.rerun_call_executions",
            return_value={"workflow_id": "wf-after-retry", "merged": False},
        ),
    ):
        resp_ok = auth_client.post(url, body, format="json")

    assert resp_ok.status_code == status.HTTP_200_OK
    assert attempts == 2
    mock_sleep.assert_called_once_with(0.05)

    # Persistent deadlock (both attempts fail) maps to 409 Conflict, never 500.
    test_execution.status = TestExecution.ExecutionStatus.COMPLETED
    test_execution.execution_metadata = {}
    test_execution.save(update_fields=["status", "execution_metadata"])
    call_execution.eval_outputs = {"eval1": {"score": 0.9}}
    call_execution.save(update_fields=["eval_outputs"])

    with (
        patch.object(
            CallExecution.objects,
            "select_for_update",
            side_effect=lambda *a, **k: (_ for _ in ()).throw(make_deadlock()),
        ),
        patch("time.sleep") as mock_sleep_2,
        patch("simulate.temporal.client.rerun_call_executions") as mock_rerun_2,
    ):
        resp_409 = auth_client.post(url, body, format="json")

    assert resp_409.status_code == status.HTTP_409_CONFLICT
    assert _EVAL_ALREADY_RUNNING in resp_409.content.decode()
    mock_sleep_2.assert_called_once_with(0.05)
    mock_rerun_2.assert_not_called()

    # Non-deadlock OperationalError is not retried and surfaces as 500.
    with (
        patch.object(
            CallExecution.objects,
            "select_for_update",
            side_effect=OperationalError("connection refused"),
        ),
        patch("time.sleep") as mock_sleep_3,
    ):
        resp_500 = auth_client.post(url, body, format="json")

    assert resp_500.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    mock_sleep_3.assert_not_called()


@pytest.mark.parametrize("route", ["chosen-calls", "whole-runs"])
def test_eval_only_rerun_passes_active_workflow_id_none_despite_stale_marker(
    route, auth_client, run_test, test_execution, call_execution
):
    test_execution.execution_metadata = {"active_rerun_workflow_id": "stale-wf-999"}
    test_execution.save(update_fields=["execution_metadata"])
    url, body = _eval_only_rerun_of(route, run_test, test_execution, call_execution)

    with patch(
        "simulate.temporal.client.rerun_call_executions",
        return_value={"workflow_id": "new-wf-1", "merged": False},
    ) as mock_rerun:
        response = auth_client.post(url, body, format="json")

    assert response.status_code == status.HTTP_200_OK
    mock_rerun.assert_called_once()
    assert mock_rerun.call_args.kwargs["active_workflow_id"] is None
    test_execution.refresh_from_db()
    assert (
        test_execution.execution_metadata.get("active_rerun_workflow_id") == "new-wf-1"
    )


@pytest.mark.django_db(transaction=True)
def test_settle_completing_during_dispatch_is_reverted_to_evaluating_with_w1_tracked(
    auth_client, run_test, test_execution, call_execution
):
    from simulate.services.scoring_status import SETTLE_FROM_STATUSES

    url, body = _eval_only_rerun_of(
        "chosen-calls", run_test, test_execution, call_execution
    )

    def settle_completes_during_dispatch(**_kwargs):
        # Mirrors settle_run's unlocked conditional update completing the run mid-RPC.
        moved = TestExecution.objects.filter(
            id=test_execution.id, status__in=SETTLE_FROM_STATUSES
        ).update(
            status=TestExecution.ExecutionStatus.COMPLETED,
            completed_at=timezone.now(),
            picked_up_by_executor=False,
        )
        assert moved == 1
        return {"workflow_id": "wf-w1", "merged": False}

    with patch(
        "simulate.temporal.client.rerun_call_executions",
        side_effect=settle_completes_during_dispatch,
    ):
        response = auth_client.post(url, body, format="json")

    assert response.status_code == status.HTTP_200_OK
    test_execution.refresh_from_db()
    assert test_execution.status == TestExecution.ExecutionStatus.EVALUATING
    assert test_execution.picked_up_by_executor is True
    assert test_execution.execution_metadata.get("active_rerun_workflow_id") == "wf-w1"
    assert "eval_only_rerun_claim" not in test_execution.execution_metadata

    with patch("simulate.temporal.client.rerun_call_executions") as mock_second:
        second = auth_client.post(url, body, format="json")
    assert second.status_code == status.HTTP_409_CONFLICT
    mock_second.assert_not_called()


def test_bulk_eval_only_worker_crash_after_e1_leaves_e2_unclaimed(
    auth_client,
    run_test,
    test_execution,
    call_execution,
    test_execution_2,
    call_execution_te2,
):
    url = f"/simulate/run-tests/{run_test.id}/rerun-test-executions/"
    calls_seen = 0

    def crash_after_first_dispatch(*, test_execution_id, **_kwargs):
        nonlocal calls_seen
        calls_seen += 1
        if calls_seen == 1:
            return {"workflow_id": "wf-e1-ok", "merged": False}
        raise AssertionError("second execution should not have been dispatched")

    from simulate.services import hosted_runner

    real_resolve = hosted_runner.resolve_run_agent_version
    resolve_count = 0
    crashed_execution_ids = []

    def crash_on_second_run(rt, execution, *args, **kwargs):
        nonlocal resolve_count
        resolve_count += 1
        if resolve_count == 2:
            crashed_execution_ids.append(execution.id)
            raise RuntimeError("worker crashed before second execution")
        return real_resolve(rt, execution, *args, **kwargs)

    with (
        patch(
            "simulate.services.hosted_runner.resolve_run_agent_version",
            side_effect=crash_on_second_run,
        ),
        patch(
            "simulate.temporal.client.rerun_call_executions",
            side_effect=crash_after_first_dispatch,
        ),
    ):
        response = auth_client.post(
            url,
            {
                "rerun_type": "eval_only",
                "test_execution_ids": [
                    str(test_execution.id),
                    str(test_execution_2.id),
                ],
            },
            format="json",
        )

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert len(crashed_execution_ids) == 1
    unclaimed = TestExecution.objects.get(id=crashed_execution_ids[0])
    assert unclaimed.status == TestExecution.ExecutionStatus.COMPLETED
    assert "eval_only_rerun_claim" not in (unclaimed.execution_metadata or {})
    assert (
        CallExecutionSnapshot.objects.filter(
            call_execution__test_execution_id=unclaimed.id
        ).count()
        == 0
    )


def test_all_calls_failing_non_db_staging_does_not_claim_execution(
    auth_client, test_execution, call_execution
):
    url = f"/simulate/test-executions/{test_execution.id}/rerun-calls/"
    with (
        patch(
            "simulate.services.call_rerun.eval_snapshot",
            side_effect=ValueError("bad snapshot"),
        ),
        patch("simulate.temporal.client.rerun_call_executions") as mock_rerun,
    ):
        response = auth_client.post(
            url,
            {"rerun_type": "eval_only", "call_execution_ids": [str(call_execution.id)]},
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK
    test_execution.refresh_from_db()
    assert test_execution.status == TestExecution.ExecutionStatus.COMPLETED
    assert "eval_only_rerun_claim" not in (test_execution.execution_metadata or {})
    mock_rerun.assert_not_called()


def test_sequential_eval_only_reruns_restore_latest_completed_verdicts(
    auth_client, test_execution, call_execution
):
    url = f"/simulate/test-executions/{test_execution.id}/rerun-calls/"
    body = {"rerun_type": "eval_only", "call_execution_ids": [str(call_execution.id)]}

    with patch(
        "simulate.temporal.client.rerun_call_executions",
        return_value={"workflow_id": "wf-seq-1", "merged": False},
    ):
        r1 = auth_client.post(url, body, format="json")
    assert r1.status_code == status.HTTP_200_OK

    updated_verdict = {"eval1": {"score": 0.99, "output": "updated"}}
    CallExecution.objects.filter(id=call_execution.id).update(
        eval_outputs=updated_verdict
    )
    TestExecution.objects.filter(id=test_execution.id).update(
        status=TestExecution.ExecutionStatus.COMPLETED,
        execution_metadata={},
    )

    with patch(
        "simulate.temporal.client.rerun_call_executions",
        side_effect=TimeoutError("temporal down"),
    ):
        r2 = auth_client.post(url, body, format="json")
    assert r2.status_code == status.HTTP_200_OK
    call_execution.refresh_from_db()
    assert call_execution.eval_outputs == updated_verdict
    test_execution.refresh_from_db()
    assert test_execution.status == TestExecution.ExecutionStatus.COMPLETED


@pytest.mark.parametrize(
    "terminal_status",
    [
        TestExecution.ExecutionStatus.FAILED,
        TestExecution.ExecutionStatus.CANCELLED,
    ],
)
def test_failed_and_cancelled_runs_remain_eval_only_rerunnable(
    terminal_status, auth_client, test_execution, call_execution
):
    test_execution.status = terminal_status
    test_execution.save(update_fields=["status"])
    url = f"/simulate/test-executions/{test_execution.id}/rerun-calls/"

    with patch(
        "simulate.temporal.client.rerun_call_executions",
        return_value={"workflow_id": "wf-terminal-ok", "merged": False},
    ):
        response = auth_client.post(
            url,
            {"rerun_type": "eval_only", "call_execution_ids": [str(call_execution.id)]},
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK
    test_execution.refresh_from_db()
    assert test_execution.status == TestExecution.ExecutionStatus.EVALUATING


@pytest.mark.parametrize("route", ["chosen-calls", "whole-runs"])
@pytest.mark.parametrize("outcome", ["superseded", "cancelled"])
def test_superseded_or_cancelled_eval_only_dispatch_reports_error_and_restores_slots(
    route, outcome, auth_client, run_test, test_execution, call_execution
):
    from simulate.services.call_rerun import EVAL_ONLY_CLAIM_KEY

    # Pre-load a stale copy before R1's Tx1; write a foreign claim token to simulate genuine supersession.
    stale_run = TestExecution.objects.get(id=test_execution.id)
    url, body = _eval_only_rerun_of(route, run_test, test_execution, call_execution)

    def mutate_during_dispatch(**_kwargs):
        if outcome == "superseded":
            stale_meta = dict(stale_run.execution_metadata or {})
            stale_meta["column_order"] = ["eval1", "tool_eval_1"]
            stale_meta[EVAL_ONLY_CLAIM_KEY] = {
                "token": "foreign-r2-token",
                "claimed_at": (timezone.now() - timedelta(seconds=300)).isoformat(),
            }
            stale_run.execution_metadata = stale_meta
            stale_run.save(update_fields=["execution_metadata"])
            return {"workflow_id": "wf-superseded-real-meta", "merged": False}
        TestExecution.objects.filter(id=test_execution.id).update(
            status=TestExecution.ExecutionStatus.CANCELLED
        )
        return {"workflow_id": "wf-cancelled-real", "merged": False}

    expected_error = (
        "superseded before dispatch was recorded"
        if outcome == "superseded"
        else "cancelled before dispatch was recorded"
    )
    expected_wf = (
        "wf-superseded-real-meta" if outcome == "superseded" else "wf-cancelled-real"
    )

    with (
        patch(
            "simulate.temporal.client.rerun_call_executions",
            side_effect=mutate_during_dispatch,
        ),
        patch(
            "simulate.temporal.client.terminate_eval_only_rerun_workflow",
            return_value=True,
        ) as mock_terminate,
    ):
        response = auth_client.post(url, body, format="json")

    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    assert "can be retried" in data["message"]
    assert "initiated successfully" not in data["message"]

    if route == "chosen-calls":
        assert data["dispatch_error"] == expected_error
        assert data["successful_reruns"] == []
        assert data["success_count"] == 0
        assert data["failure_count"] == 1
        assert data["failed_reruns"] == [
            {
                "call_execution_id": str(call_execution.id),
                "error": f"Async dispatch failed: {expected_error}",
            }
        ]
    else:
        assert data["overall_success_count"] == 0
        assert data["overall_failure_count"] == 1
        assert len(data["results"]) == 1
        entry = data["results"][0]
        assert entry["dispatch_error"] == expected_error
        assert entry["successful_reruns"] == []
        assert entry["success_count"] == 0
        assert entry["failure_count"] == 1
        assert entry["failed_reruns"] == [
            {
                "call_execution_id": str(call_execution.id),
                "error": f"Async dispatch failed: {expected_error}",
            }
        ]

    mock_terminate.assert_called_once_with(
        expected_wf,
        call_execution_ids=[str(call_execution.id)],
        rerun_id=None,
        reason=expected_error,
    )
    call_execution.refresh_from_db()
    assert call_execution.eval_outputs == {"eval1": {"score": 0.9}}
    assert call_execution.call_metadata["eval_started"] is True
    assert call_execution.call_metadata["eval_completed"] is True
    assert call_execution.call_metadata["rerun_dispatch_failed"] == expected_error
    test_execution.refresh_from_db()
    assert "active_rerun_workflow_id" not in (test_execution.execution_metadata or {})
    if outcome == "superseded":
        assert test_execution.status == TestExecution.ExecutionStatus.COMPLETED
        assert test_execution.picked_up_by_executor is False
        assert test_execution.execution_metadata["column_order"] == [
            "eval1",
            "tool_eval_1",
        ]
        assert test_execution.execution_metadata["rerun_dispatch_failed"] == (
            expected_error
        )
        with patch(
            "simulate.temporal.client.rerun_call_executions",
            return_value={"workflow_id": "wf-retry-after-superseded", "merged": False},
        ):
            retry = auth_client.post(url, body, format="json")
        assert retry.status_code == status.HTTP_200_OK
        assert "initiated successfully" in retry.json()["message"]


def test_put_back_skips_calls_restaged_by_later_eval_only_rerun_1_3_vs_2_4(
    auth_client, run_test, test_execution, scenario
):
    eval_template = EvalTemplate.objects.create(
        name="overlap guard eval",
        config={"required_keys": ["conversation"], "output": "Pass/Fail"},
        owner="system",
    )
    SimulateEvalConfig.objects.create(
        name="overlap guard config",
        eval_template=eval_template,
        run_test=run_test,
        config={},
        mapping={"output": "transcript"},
    )

    def _make_call(idx: int, score_a: float, score_b: float) -> CallExecution:
        return CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number="+1234567890",
            status=CallExecution.CallStatus.COMPLETED,
            service_provider_call_id=f"vapi-overlap-{idx}",
            eval_outputs={
                "eval1": {"score": score_a},
                "eval2": {"score": score_b},
            },
            call_metadata={"eval_started": True, "eval_completed": True},
        )

    call_1 = _make_call(1, 0.1, 0.11)
    call_2 = _make_call(2, 0.2, 0.22)
    call_3 = _make_call(3, 0.3, 0.33)
    call_4 = _make_call(4, 0.4, 0.44)
    fresh_w2_verdict = {"score": 0.99, "output": "fresh from W2"}

    url = f"/simulate/test-executions/{test_execution.id}/rerun-calls/"
    calls_seen = 0

    def r2_takes_over_2_to_4_during_r1_dispatch(**_kwargs):
        nonlocal calls_seen
        calls_seen += 1
        if calls_seen == 1:
            # Erase R1's claim so R2 is admitted on calls 2-4, and simulate W2 writing F2 on call 2.
            TestExecution.objects.filter(id=test_execution.id).update(
                status=TestExecution.ExecutionStatus.COMPLETED,
                execution_metadata={},
            )
            r2_resp = auth_client.post(
                url,
                {
                    "rerun_type": "eval_only",
                    "call_execution_ids": [
                        str(call_2.id),
                        str(call_3.id),
                        str(call_4.id),
                    ],
                },
                format="json",
            )
            assert r2_resp.status_code == status.HTTP_200_OK
            CallExecution.objects.filter(id=call_2.id).update(
                eval_outputs={"eval1": fresh_w2_verdict}
            )
            # Call 1's own child moved to ANALYZING before W1 was cancelled; it must still be put back.
            CallExecution.objects.filter(id=call_1.id).update(
                status=CallExecution.CallStatus.ANALYZING
            )
            return {"workflow_id": "wf-r1-1-3", "merged": False}
        return {"workflow_id": "wf-r2-2-4", "merged": False}

    with (
        patch(
            "simulate.temporal.client.rerun_call_executions",
            side_effect=r2_takes_over_2_to_4_during_r1_dispatch,
        ),
        patch(
            "simulate.temporal.client.terminate_eval_only_rerun_workflow",
            return_value=True,
        ) as mock_terminate,
    ):
        r1 = auth_client.post(
            url,
            {
                "rerun_type": "eval_only",
                "call_execution_ids": [
                    str(call_1.id),
                    str(call_2.id),
                    str(call_3.id),
                ],
            },
            format="json",
        )

    assert r1.status_code == status.HTTP_200_OK
    assert r1.json()["dispatch_error"] == "superseded before dispatch was recorded"
    mock_terminate.assert_called_once()
    assert mock_terminate.call_args.args == ("wf-r1-1-3",)
    assert set(mock_terminate.call_args.kwargs["call_execution_ids"]) == {
        str(call_1.id),
        str(call_2.id),
        str(call_3.id),
    }
    assert (
        mock_terminate.call_args.kwargs["reason"]
        == "superseded before dispatch was recorded"
    )

    for call in (call_1, call_2, call_3, call_4):
        call.refresh_from_db()

    # Call 1 was only owned by R1 -> restored from R1's snapshot (including status out of ANALYZING).
    assert call_1.status == CallExecution.CallStatus.COMPLETED
    assert call_1.eval_outputs == {"eval1": {"score": 0.1}, "eval2": {"score": 0.11}}
    assert call_1.call_metadata["eval_started"] is True
    assert call_1.call_metadata["eval_completed"] is True
    assert (
        call_1.call_metadata["rerun_dispatch_failed"]
        == "superseded before dispatch was recorded"
    )

    # Calls 2 and 3 were re-staged by R2 -> R1 skips them and leaves their slots and flags alone.
    assert call_2.eval_outputs == {"eval1": fresh_w2_verdict}
    assert call_2.call_metadata["eval_started"] is False
    assert call_2.call_metadata["eval_completed"] is False
    assert "rerun_dispatch_failed" not in call_2.call_metadata

    assert call_3.eval_outputs == {}
    assert call_3.call_metadata["eval_started"] is False
    assert call_3.call_metadata["eval_completed"] is False
    assert "rerun_dispatch_failed" not in call_3.call_metadata

    # Call 4 was never in R1 -> untouched.
    assert call_4.eval_outputs == {}
    assert call_4.call_metadata["eval_started"] is False
    assert call_4.call_metadata["eval_completed"] is False
    assert "rerun_dispatch_failed" not in call_4.call_metadata

    # Once W2 finishes calls 2-4, the run is settleable (not stranded in EVALUATING by call 1).
    for call in (call_2, call_3, call_4):
        CallExecution.objects.filter(id=call.id).update(
            status=CallExecution.CallStatus.COMPLETED,
            call_metadata={"eval_started": True, "eval_completed": True},
        )
    from simulate.services.scoring_status import settleable_run_ids

    assert test_execution.id in list(settleable_run_ids())


@pytest.mark.parametrize(
    "call_phase_status",
    [
        CallExecution.CallStatus.PENDING,
        CallExecution.CallStatus.REGISTERED,
        CallExecution.CallStatus.ONGOING,
    ],
)
def test_put_back_skips_calls_reset_to_call_phase_by_concurrent_call_and_eval(
    call_phase_status, auth_client, test_execution, call_execution, call_execution_2
):
    url = f"/simulate/test-executions/{test_execution.id}/rerun-calls/"

    def concurrent_call_and_eval_resets_call_2(**_kwargs):
        # Concurrent call_and_eval resets call_execution_2 to a call phase and clears its verdicts.
        CallExecution.objects.filter(id=call_execution_2.id).update(
            status=call_phase_status,
            eval_outputs={},
            call_metadata={"eval_started": False, "eval_completed": False},
        )
        TestExecution.objects.filter(id=test_execution.id).update(
            status=TestExecution.ExecutionStatus.RUNNING,
            execution_metadata={"active_rerun_workflow_id": "wf-call-and-eval"},
        )
        return {"workflow_id": "wf-r1-vs-cae", "merged": False}

    with (
        patch(
            "simulate.temporal.client.rerun_call_executions",
            side_effect=concurrent_call_and_eval_resets_call_2,
        ),
        patch(
            "simulate.temporal.client.terminate_eval_only_rerun_workflow",
            return_value=True,
        ),
    ):
        response = auth_client.post(
            url,
            {
                "rerun_type": "eval_only",
                "call_execution_ids": [
                    str(call_execution.id),
                    str(call_execution_2.id),
                ],
            },
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK
    assert (
        response.json()["dispatch_error"] == "superseded before dispatch was recorded"
    )
    call_execution.refresh_from_db()
    call_execution_2.refresh_from_db()

    # Call 1 stayed COMPLETED -> restored.
    assert call_execution.eval_outputs == {"eval1": {"score": 0.9}}
    assert call_execution.call_metadata["eval_completed"] is True
    assert (
        call_execution.call_metadata["rerun_dispatch_failed"]
        == "superseded before dispatch was recorded"
    )

    # Call 2 is back in a call phase -> skipped completely, leaving empty verdicts and flags alone.
    assert call_execution_2.status == call_phase_status
    assert call_execution_2.eval_outputs == {}
    assert call_execution_2.call_metadata["eval_started"] is False
    assert call_execution_2.call_metadata["eval_completed"] is False
    assert "rerun_dispatch_failed" not in call_execution_2.call_metadata


def test_terminate_eval_only_rerun_workflow_stops_parent_then_initiated_children():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from temporalio.service import RPCError, RPCStatusCode

    from simulate.temporal.client import terminate_eval_only_rerun_workflow
    from simulate.temporal.constants import RERUN_CALL_EXECUTION_WORKFLOW_ID_PREFIX

    # Case 1: Parent terminated first, then only children present in frozen history are terminated.
    events_log: list[tuple[str, str]] = []
    child_event = SimpleNamespace(
        HasField=lambda field: (
            field == "start_child_workflow_execution_initiated_event_attributes"
        ),
        start_child_workflow_execution_initiated_event_attributes=SimpleNamespace(
            workflow_id=f"{RERUN_CALL_EXECUTION_WORKFLOW_ID_PREFIX}-call-1-9001"
        ),
    )
    other_event = SimpleNamespace(HasField=lambda _field: False)

    def _make_handle(wf_id: str):
        handle = AsyncMock()

        async def _terminate(*, reason=None):
            events_log.append(("terminate", wf_id))

        async def _fetch_history():
            events_log.append(("fetch_history", wf_id))
            return SimpleNamespace(events=[other_event, child_event])

        handle.terminate.side_effect = _terminate
        handle.fetch_history.side_effect = _fetch_history
        return handle

    fake_client = MagicMock()
    fake_client.get_workflow_handle.side_effect = _make_handle

    with patch(
        "tfc.temporal.common.client.get_client",
        new=AsyncMock(return_value=fake_client),
    ):
        ok = terminate_eval_only_rerun_workflow(
            "rerun-coord-eval-run1-9001",
            call_execution_ids=["call-1", "call-2"],
            rerun_id="9001",
            reason="cancelled before dispatch was recorded",
        )

    assert ok is True
    assert events_log == [
        ("terminate", "rerun-coord-eval-run1-9001"),
        ("fetch_history", "rerun-coord-eval-run1-9001"),
        ("terminate", f"{RERUN_CALL_EXECUTION_WORKFLOW_ID_PREFIX}-call-1-9001"),
    ]

    # Case 2: No initiated children in history -> zero child terminate RPCs.
    events_log.clear()

    def _make_empty_history_handle(wf_id: str):
        handle = AsyncMock()

        async def _terminate(*, reason=None):
            events_log.append(("terminate", wf_id))

        async def _fetch_history():
            events_log.append(("fetch_history", wf_id))
            return SimpleNamespace(events=[other_event])

        handle.terminate.side_effect = _terminate
        handle.fetch_history.side_effect = _fetch_history
        return handle

    fake_client.get_workflow_handle.side_effect = _make_empty_history_handle
    with patch(
        "tfc.temporal.common.client.get_client",
        new=AsyncMock(return_value=fake_client),
    ):
        ok_empty = terminate_eval_only_rerun_workflow(
            "rerun-coord-eval-run1-9002",
            call_execution_ids=["call-1", "call-2"],
            rerun_id="9002",
        )
    assert ok_empty is True
    assert events_log == [
        ("terminate", "rerun-coord-eval-run1-9002"),
        ("fetch_history", "rerun-coord-eval-run1-9002"),
    ]

    # Case 3: History fetch error falls back to terminating deterministic child IDs (NOT_FOUND ok).
    events_log.clear()

    def _make_fallback_handle(wf_id: str):
        handle = AsyncMock()

        async def _terminate(*, reason=None):
            events_log.append(("terminate", wf_id))
            if wf_id.endswith("-call-2-9003"):
                raise RPCError("not found", RPCStatusCode.NOT_FOUND, b"")

        async def _fetch_history():
            raise RPCError("unavailable", RPCStatusCode.UNAVAILABLE, b"")

        handle.terminate.side_effect = _terminate
        handle.fetch_history.side_effect = _fetch_history
        return handle

    fake_client.get_workflow_handle.side_effect = _make_fallback_handle
    with patch(
        "tfc.temporal.common.client.get_client",
        new=AsyncMock(return_value=fake_client),
    ):
        ok_fallback = terminate_eval_only_rerun_workflow(
            "rerun-coord-eval-run1-9003",
            call_execution_ids=["call-1", "call-2"],
            rerun_id="9003",
        )
    assert ok_fallback is True
    assert events_log[0] == ("terminate", "rerun-coord-eval-run1-9003")
    assert set(events_log[1:]) == {
        ("terminate", f"{RERUN_CALL_EXECUTION_WORKFLOW_ID_PREFIX}-call-1-9003"),
        ("terminate", f"{RERUN_CALL_EXECUTION_WORKFLOW_ID_PREFIX}-call-2-9003"),
    }


@pytest.mark.parametrize(
    ("snapshot_status", "expected_status"),
    [
        (CallExecution.CallStatus.COMPLETED, CallExecution.CallStatus.COMPLETED),
        (CallExecution.CallStatus.FAILED, CallExecution.CallStatus.FAILED),
        (CallExecution.CallStatus.CANCELLED, CallExecution.CallStatus.CANCELLED),
        (CallExecution.CallStatus.ANALYZING, CallExecution.CallStatus.COMPLETED),
        (None, CallExecution.CallStatus.COMPLETED),
    ],
)
def test_put_back_restores_analyzing_call_status_from_snapshot_or_defaults_completed(
    snapshot_status, expected_status, call_execution
):
    from simulate.services.call_rerun import restore_eval_only_rerun_state

    snapshot = CallExecutionSnapshot.objects.create(
        call_execution=call_execution,
        rerun_type=CallExecutionSnapshot.RerunType.EVAL_ONLY,
        status=snapshot_status,
        eval_outputs={"eval1": {"score": 0.9}},
    )
    CallExecution.objects.filter(id=call_execution.id).update(
        status=CallExecution.CallStatus.ANALYZING,
        eval_outputs={},
        call_metadata={"eval_started": False, "eval_completed": False},
    )

    restore_eval_only_rerun_state(
        [str(call_execution.id)],
        "cancelled before dispatch was recorded",
        snapshot_ids={str(call_execution.id): snapshot.id},
    )

    call_execution.refresh_from_db()
    assert call_execution.status == expected_status
    assert call_execution.eval_outputs == {"eval1": {"score": 0.9}}
    assert call_execution.call_metadata["eval_started"] is True
    assert call_execution.call_metadata["eval_completed"] is True


@pytest.mark.parametrize("mode", ["superseded", "rollback"])
@pytest.mark.parametrize(
    "pre_status",
    [
        TestExecution.ExecutionStatus.FAILED,
        TestExecution.ExecutionStatus.CANCELLED,
    ],
)
def test_unowned_evaluating_reverts_for_failed_zero_completed_calls_on_superseded_and_rollback(
    mode, pre_status, auth_client, test_execution, call_execution
):
    from simulate.services.call_rerun import EVAL_ONLY_CLAIM_KEY

    test_execution.status = pre_status
    test_execution.save(update_fields=["status"])
    call_execution.status = CallExecution.CallStatus.FAILED
    call_execution.save(update_fields=["status"])
    stale_run = TestExecution.objects.get(id=test_execution.id)
    url = f"/simulate/test-executions/{test_execution.id}/rerun-calls/"
    body = {"rerun_type": "eval_only", "call_execution_ids": [str(call_execution.id)]}

    def stale_metadata_save_during_dispatch(**_kwargs):
        stale_meta = dict(stale_run.execution_metadata or {})
        stale_meta["column_order"] = ["eval1", "tool_eval_1"]
        if mode == "superseded":
            stale_meta[EVAL_ONLY_CLAIM_KEY] = {
                "token": "expired-foreign-owner",
                "claimed_at": (timezone.now() - timedelta(seconds=300)).isoformat(),
            }
        stale_run.execution_metadata = stale_meta
        stale_run.save(update_fields=["execution_metadata"])
        if mode == "rollback":
            raise TimeoutError("temporal dispatch timed out")
        return {"workflow_id": "wf-superseded-zero-completed", "merged": False}

    with (
        patch(
            "simulate.temporal.client.rerun_call_executions",
            side_effect=stale_metadata_save_during_dispatch,
        ),
        patch(
            "simulate.temporal.client.terminate_eval_only_rerun_workflow",
            return_value=True,
        ),
    ):
        response = auth_client.post(url, body, format="json")

    assert response.status_code == status.HTTP_200_OK
    assert "can be retried" in response.json()["message"]
    call_execution.refresh_from_db()
    assert call_execution.eval_outputs == {"eval1": {"score": 0.9}}
    test_execution.refresh_from_db()
    assert test_execution.status == pre_status
    assert test_execution.picked_up_by_executor is False
    assert test_execution.execution_metadata["column_order"] == [
        "eval1",
        "tool_eval_1",
    ]

    with patch(
        "simulate.temporal.client.rerun_call_executions",
        return_value={"workflow_id": "wf-retry-ok", "merged": False},
    ):
        retry = auth_client.post(url, body, format="json")
    assert retry.status_code == status.HTTP_200_OK
    assert "initiated successfully" in retry.json()["message"]


@pytest.mark.parametrize(
    "open_kind",
    ["pending_placeholder", "csat_running", "non_terminal_call", "newer_eval_queued"],
)
def test_unowned_evaluating_does_not_revert_when_open_grading_remains(
    open_kind, auth_client, test_execution, call_execution, call_execution_2
):
    from simulate.services.call_rerun import EVAL_ONLY_CLAIM_KEY
    from simulate.services.harness_run_evals import EVAL_QUEUED_KEY

    stale_run = TestExecution.objects.get(id=test_execution.id)
    url = f"/simulate/test-executions/{test_execution.id}/rerun-calls/"
    body = {"rerun_type": "eval_only", "call_execution_ids": [str(call_execution.id)]}

    def stale_save_with_sibling_open_grading(**_kwargs):
        stale_meta = dict(stale_run.execution_metadata or {})
        stale_meta["column_order"] = ["eval1"]
        stale_meta[EVAL_ONLY_CLAIM_KEY] = {
            "token": "expired-foreign-owner",
            "claimed_at": (timezone.now() - timedelta(seconds=300)).isoformat(),
        }
        stale_run.execution_metadata = stale_meta
        stale_run.save(update_fields=["execution_metadata"])
        if open_kind == "pending_placeholder":
            CallExecution.objects.filter(id=call_execution_2.id).update(
                eval_outputs={"eval1": {"status": "pending"}}
            )
        elif open_kind == "csat_running":
            CallExecution.objects.filter(id=call_execution_2.id).update(
                call_metadata={
                    **(call_execution_2.call_metadata or {}),
                    "csat_status": "running",
                }
            )
        elif open_kind == "non_terminal_call":
            CallExecution.objects.filter(id=call_execution_2.id).update(
                status=CallExecution.CallStatus.ONGOING
            )
        else:
            future_stamp = (timezone.now() + timedelta(seconds=10)).isoformat()
            CallExecution.objects.filter(id=call_execution_2.id).update(
                call_metadata={
                    **(call_execution_2.call_metadata or {}),
                    EVAL_QUEUED_KEY: {"cfg-new": future_stamp},
                }
            )
        return {"workflow_id": "wf-superseded-open-sibling", "merged": False}

    with (
        patch(
            "simulate.temporal.client.rerun_call_executions",
            side_effect=stale_save_with_sibling_open_grading,
        ),
        patch(
            "simulate.temporal.client.terminate_eval_only_rerun_workflow",
            return_value=True,
        ),
    ):
        response = auth_client.post(url, body, format="json")

    assert response.status_code == status.HTTP_200_OK
    assert (
        response.json()["dispatch_error"] == "superseded before dispatch was recorded"
    )
    test_execution.refresh_from_db()
    assert test_execution.status == TestExecution.ExecutionStatus.EVALUATING
    assert test_execution.picked_up_by_executor is True


@pytest.mark.parametrize(
    "route,pre_status",
    [
        ("chosen-calls", TestExecution.ExecutionStatus.COMPLETED),
        ("whole-runs", TestExecution.ExecutionStatus.COMPLETED),
        ("chosen-calls", TestExecution.ExecutionStatus.RUNNING),
    ],
)
def test_stale_metadata_save_without_other_owner_still_records_eval_only_dispatch(
    route, pre_status, auth_client, run_test, test_execution, call_execution
):
    test_execution.status = pre_status
    test_execution.save(update_fields=["status"])
    stale_run = TestExecution.objects.get(id=test_execution.id)
    url, body = _eval_only_rerun_of(route, run_test, test_execution, call_execution)

    def stale_grid_save_during_dispatch(**_kwargs):
        stale_meta = dict(stale_run.execution_metadata or {})
        stale_meta["column_order"] = ["eval1", "tool_eval_1"]
        stale_run.execution_metadata = stale_meta
        stale_run.save(update_fields=["execution_metadata"])
        return {"workflow_id": "wf-stale-meta-recorded", "merged": False}

    with (
        patch(
            "simulate.temporal.client.rerun_call_executions",
            side_effect=stale_grid_save_during_dispatch,
        ),
        patch(
            "simulate.temporal.client.terminate_eval_only_rerun_workflow",
            return_value=True,
        ) as mock_terminate,
    ):
        response = auth_client.post(url, body, format="json")

    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    assert "initiated successfully" in data["message"]
    if route == "chosen-calls":
        assert data["dispatch_error"] is None
        assert data["successful_reruns"] == [str(call_execution.id)]
        assert data["failed_reruns"] == []
    else:
        assert data["overall_success_count"] == 1
        assert data["overall_failure_count"] == 0
        assert data["results"][0]["dispatch_error"] is None
        assert data["results"][0]["successful_reruns"] == [str(call_execution.id)]
        assert data["results"][0]["failed_reruns"] == []

    mock_terminate.assert_not_called()
    test_execution.refresh_from_db()
    expected_status = (
        TestExecution.ExecutionStatus.RUNNING
        if pre_status == TestExecution.ExecutionStatus.RUNNING
        else TestExecution.ExecutionStatus.EVALUATING
    )
    assert test_execution.status == expected_status
    assert (
        test_execution.execution_metadata["active_rerun_workflow_id"]
        == "wf-stale-meta-recorded"
    )
    assert test_execution.execution_metadata["column_order"] == [
        "eval1",
        "tool_eval_1",
    ]
    assert "eval_only_rerun_claim" not in test_execution.execution_metadata
    call_execution.refresh_from_db()
    assert call_execution.eval_outputs == {}


@pytest.mark.parametrize("route", ["chosen-calls", "whole-runs"])
@pytest.mark.parametrize("block_state", ["evaluating", "active_claim"])
def test_native_call_and_eval_refused_while_evaluating_or_eval_only_claimed(
    route, block_state, auth_client, run_test, test_execution, call_execution
):
    from simulate.services.call_rerun import EVAL_ONLY_CLAIM_KEY

    if block_state == "evaluating":
        test_execution.status = TestExecution.ExecutionStatus.EVALUATING
        test_execution.save(update_fields=["status"])
    else:
        test_execution.status = (
            TestExecution.ExecutionStatus.RUNNING
            if route == "chosen-calls"
            else TestExecution.ExecutionStatus.COMPLETED
        )
        test_execution.execution_metadata = {
            EVAL_ONLY_CLAIM_KEY: {
                "token": "live-eval-only-token",
                "claimed_at": timezone.now().isoformat(),
            }
        }
        test_execution.save(update_fields=["status", "execution_metadata"])

    if route == "chosen-calls":
        url = f"/simulate/test-executions/{test_execution.id}/rerun-calls/"
        body = {
            "rerun_type": "call_and_eval",
            "call_execution_ids": [str(call_execution.id)],
        }
    else:
        url = f"/simulate/run-tests/{run_test.id}/rerun-test-executions/"
        body = {
            "rerun_type": "call_and_eval",
            "test_execution_ids": [str(test_execution.id)],
        }

    with (
        patch("simulate.views.run_test._voice_sim_gate_response", return_value=None),
        patch("simulate.views.run_test._hosted_execution_eligible", return_value=False),
        patch("simulate.temporal.client.rerun_call_executions") as mock_rerun,
    ):
        response = auth_client.post(url, body, format="json")

    assert response.status_code == status.HTTP_409_CONFLICT
    mock_rerun.assert_not_called()
    assert CallExecutionSnapshot.objects.count() == 0
    assert CreateCallExecution.objects.count() == 0
    call_execution.refresh_from_db()
    assert call_execution.status == CallExecution.CallStatus.COMPLETED
    assert call_execution.eval_outputs == {"eval1": {"score": 0.9}}


def test_overlapping_native_call_and_eval_during_eval_only_rpc_is_refused(
    auth_client, test_execution, call_execution, call_execution_2
):
    url = f"/simulate/test-executions/{test_execution.id}/rerun-calls/"
    overlap_responses = []
    calls_seen = 0

    def fire_native_call_and_eval_during_rpc(**_kwargs):
        nonlocal calls_seen
        calls_seen += 1
        if calls_seen == 1:
            overlap_responses.append(
                auth_client.post(
                    url,
                    {
                        "rerun_type": "call_and_eval",
                        "call_execution_ids": [str(call_execution_2.id)],
                    },
                    format="json",
                )
            )
            return {"workflow_id": "wf-r1-blocked-cae", "merged": False}
        return {"workflow_id": "wf-unexpected-cae", "merged": False}

    with (
        patch("simulate.views.run_test._voice_sim_gate_response", return_value=None),
        patch("simulate.views.run_test._hosted_execution_eligible", return_value=False),
        patch(
            "simulate.temporal.client.rerun_call_executions",
            side_effect=fire_native_call_and_eval_during_rpc,
        ),
    ):
        r1 = auth_client.post(
            url,
            {
                "rerun_type": "eval_only",
                "call_execution_ids": [
                    str(call_execution.id),
                    str(call_execution_2.id),
                ],
            },
            format="json",
        )

    assert len(overlap_responses) == 1
    assert overlap_responses[0].status_code == status.HTTP_409_CONFLICT
    assert (
        CallExecutionSnapshot.objects.filter(
            rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL
        ).count()
        == 0
    )
    assert CreateCallExecution.objects.count() == 0
    assert r1.status_code == status.HTTP_200_OK
    assert r1.json()["dispatch_error"] is None
    assert "initiated successfully" in r1.json()["message"]
    test_execution.refresh_from_db()
    assert test_execution.status == TestExecution.ExecutionStatus.EVALUATING
    assert (
        test_execution.execution_metadata["active_rerun_workflow_id"]
        == "wf-r1-blocked-cae"
    )


@pytest.mark.parametrize("clear_attempts_meta", [False, True])
def test_put_back_skips_call_after_call_and_eval_reset_and_dispatch_failure(
    clear_attempts_meta, auth_client, test_execution, call_execution, call_execution_2
):
    from simulate.services.call_rerun import clear_call_for_rerun
    from simulate.services.harness_worker_states import ATTEMPTS_KEY

    url = f"/simulate/test-executions/{test_execution.id}/rerun-calls/"

    def overlapping_call_and_eval_resets_and_fails(**_kwargs):
        call_execution_2.refresh_from_db()
        clear_call_for_rerun(call_execution_2, clear_metadata=False)
        call_execution_2.refresh_from_db()
        meta = dict(call_execution_2.call_metadata or {})
        if clear_attempts_meta:
            meta.pop(ATTEMPTS_KEY, None)
        CallExecution.objects.filter(id=call_execution_2.id).update(
            status=CallExecution.CallStatus.FAILED,
            ended_reason="Rerun dispatch failed: temporal timeout",
            call_metadata=meta,
        )
        raise TimeoutError("r1 temporal timeout")

    with patch(
        "simulate.temporal.client.rerun_call_executions",
        side_effect=overlapping_call_and_eval_resets_and_fails,
    ):
        response = auth_client.post(
            url,
            {
                "rerun_type": "eval_only",
                "call_execution_ids": [
                    str(call_execution.id),
                    str(call_execution_2.id),
                ],
            },
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["dispatch_error"] == "r1 temporal timeout"
    call_execution.refresh_from_db()
    call_execution_2.refresh_from_db()

    # Untouched call 1 is restored.
    assert call_execution.eval_outputs == {"eval1": {"score": 0.9}}
    assert call_execution.call_metadata["eval_completed"] is True

    # Call 2 was reset by a newer call_and_eval attempt then failed: do not refill old verdicts.
    assert call_execution_2.status == CallExecution.CallStatus.FAILED
    assert call_execution_2.eval_outputs == {}
    assert not call_execution_2.call_metadata.get("eval_completed")
    assert "rerun_dispatch_failed" not in call_execution_2.call_metadata


@pytest.mark.parametrize(
    "eval_only,active_workflow_id,expected_prefix",
    [
        (False, "rerun-coord-eval-exec-1-12345", "rerun-coord-exec-1-"),
        (True, "rerun-coord-exec-1-12345", "rerun-coord-eval-exec-1-"),
    ],
)
def test_rerun_call_executions_refuses_cross_mode_merge(
    eval_only, active_workflow_id, expected_prefix
):
    import asyncio
    from unittest.mock import AsyncMock

    from simulate.temporal.client import _rerun_call_executions_async

    handle = MagicMock()
    handle.query = AsyncMock(return_value=MagicMock(status="RUNNING"))
    handle.signal = AsyncMock()
    client = MagicMock()
    client.get_workflow_handle = MagicMock(return_value=handle)
    client.start_workflow = AsyncMock()

    with patch(
        "tfc.temporal.common.client.get_client",
        new=AsyncMock(return_value=client),
    ):
        result = asyncio.run(
            _rerun_call_executions_async(
                test_execution_id="exec-1",
                call_execution_ids=["call-1"],
                org_id="org-1",
                workspace_id="ws-1",
                eval_only=eval_only,
                active_workflow_id=active_workflow_id,
            )
        )

    client.get_workflow_handle.assert_not_called()
    client.start_workflow.assert_awaited_once()
    assert result["merged"] is False
    assert result["workflow_id"].startswith(expected_prefix)


@pytest.fixture
def plan_limit(monkeypatch):
    """The organization's free allowance is used up; records each rail checked."""
    from ee.usage.schemas.events import CheckResult
    from ee.usage.services import metering

    checked = []

    def refuse(org_id, event_type, *args, **kwargs):
        checked.append(event_type)
        return CheckResult(
            allowed=False,
            error_code="FREE_TIER_LIMIT",
            dimension="voice_sim_minutes",
            reason="Free plan limit reached",
            current_usage=60,
            limit=60,
        )

    monkeypatch.setattr("simulate.services.harness_usage.is_oss", lambda: False)
    monkeypatch.setattr(metering, "check_usage", refuse)
    return checked


def _assert_plan_limit(response):
    assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED, response.json()
    body = response.json()
    assert body["error_code"] == "FREE_TIER_LIMIT"
    assert body["dimension"] == "voice_sim_minutes"


@pytest.mark.requires_ee
class TestRerunAtThePlanLimit:
    CALLS_URL = "/simulate/test-executions/{}/rerun-calls/"
    EXECUTIONS_URL = "/simulate/run-tests/{}/rerun-test-executions/"

    @pytest.mark.parametrize("hosted", [False, True])
    @patch("simulate.temporal.client.start_simulation_runner_workflow")
    @patch("simulate.temporal.client.rerun_call_executions")
    def test_call_rerun_is_refused_before_any_call_is_reset(
        self,
        mock_rerun,
        mock_runner,
        hosted,
        auth_client,
        test_execution,
        call_execution,
        plan_limit,
        monkeypatch,
    ):
        monkeypatch.setattr(
            "simulate.views.run_test._hosted_execution_eligible",
            lambda *args, **kwargs: hosted,
        )
        original_metadata = dict(call_execution.call_metadata)

        response = auth_client.post(
            self.CALLS_URL.format(test_execution.id),
            {"rerun_type": "call_and_eval", "select_all": True},
            format="json",
        )

        _assert_plan_limit(response)
        assert plan_limit == ["voice_call"]
        mock_rerun.assert_not_called()
        mock_runner.assert_not_called()
        call_execution.refresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.COMPLETED
        assert call_execution.call_metadata == original_metadata

    @patch("simulate.temporal.client.rerun_call_executions")
    def test_an_evals_only_rerun_still_runs(
        self, mock_rerun, auth_client, test_execution, call_execution, plan_limit
    ):
        mock_rerun.return_value = {"workflow_id": "test-workflow-id", "merged": False}

        response = auth_client.post(
            self.CALLS_URL.format(test_execution.id),
            {"rerun_type": "eval_only", "select_all": True},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert plan_limit == []

    @patch("simulate.services.native_run_budget.resume_native_voice_run")
    @patch("simulate.services.hosted_harness.resume_run")
    def test_resume_is_refused_while_the_org_is_at_its_cap(
        self,
        resume_run,
        resume_native,
        auth_client,
        test_execution,
        call_execution,
        plan_limit,
    ):
        response = auth_client.post(
            self.CALLS_URL.format(test_execution.id),
            {"rerun_type": "call_and_eval", "unfinished_only": True},
            format="json",
        )

        _assert_plan_limit(response)
        resume_run.assert_not_called()
        resume_native.assert_not_called()

    @patch("simulate.views.run_test._voice_sim_gate_response", return_value=None)
    @patch("simulate.temporal.client.rerun_call_executions")
    def test_execution_rerun_is_refused_before_any_call_is_reset(
        self,
        mock_rerun,
        _voice_gate,
        auth_client,
        run_test,
        test_execution,
        call_execution,
        plan_limit,
    ):
        response = auth_client.post(
            self.EXECUTIONS_URL.format(run_test.id),
            {
                "rerun_type": "call_and_eval",
                "test_execution_ids": [str(test_execution.id)],
            },
            format="json",
        )

        _assert_plan_limit(response)
        assert plan_limit == ["voice_call"]
        mock_rerun.assert_not_called()
        call_execution.refresh_from_db()
        assert call_execution.status == CallExecution.CallStatus.COMPLETED


@pytest.mark.django_db(transaction=True)
def test_cancel_test_cancels_eval_only_analyzing_and_leaves_fresh_analyzing_intact(
    monkeypatch,
    test_execution,
    call_execution,
    call_execution_2,
    scenario,
):
    """DB cancel cancels eval-only ANALYZING and call-phase calls, strips
    eval-only stamps, releases phones / ends provider calls ONLY for call-phase
    calls, and leaves unstamped fresh ANALYZING calls untouched."""
    import sys
    import types
    from types import SimpleNamespace

    from simulate.services.test_executor import TestExecutor

    try:
        import ee.voice.services.types.voice  # noqa: F401
    except ImportError:
        for pkg_name in (
            "ee",
            "ee.voice",
            "ee.voice.services",
            "ee.voice.services.types",
        ):
            if pkg_name not in sys.modules:
                pkg = types.ModuleType(pkg_name)
                pkg.__path__ = []
                monkeypatch.setitem(sys.modules, pkg_name, pkg)
        voice_types_mod = types.ModuleType("ee.voice.services.types.voice")
        voice_types_mod.EndCallInput = lambda **kwargs: SimpleNamespace(**kwargs)
        monkeypatch.setitem(
            sys.modules, "ee.voice.services.types.voice", voice_types_mod
        )

    test_execution.status = TestExecution.ExecutionStatus.EVALUATING
    test_execution.execution_metadata = {"eval_only_rerun_claim": {"token": "keep"}}
    test_execution.save(update_fields=["status", "execution_metadata"])

    # Call 1: stamped eval-only ANALYZING call (cancelled, no provider end_call).
    call_execution.status = CallExecution.CallStatus.ANALYZING
    call_execution.service_provider_call_id = "vapi-analyzing-call"
    call_execution.call_metadata = {
        "call_direction": "outbound",
        "simulation_phone_id": "phone-analyzing",
        "eval_only_rerun_id": "e1733000000000deadbeef",
        "eval_only_prior_status": CallExecution.CallStatus.COMPLETED,
    }
    call_execution.save(
        update_fields=["status", "service_provider_call_id", "call_metadata"]
    )

    # Call 2: ongoing outbound voice call (cancelled + release phone + end_call).
    call_execution_2.status = CallExecution.CallStatus.ONGOING
    call_execution_2.service_provider_call_id = "vapi-ongoing-call"
    call_execution_2.provider_call_data = {"vapi": {"id": "vapi-ongoing-call"}}
    call_execution_2.call_metadata = {
        "call_direction": "outbound",
        "simulation_phone_id": "phone-ongoing",
    }
    call_execution_2.save(
        update_fields=[
            "status",
            "service_provider_call_id",
            "provider_call_data",
            "call_metadata",
        ]
    )

    # Call 3: fresh unstamped ANALYZING call (must remain ANALYZING untouched).
    fresh_analyzing = CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        phone_number="+1234567890",
        status=CallExecution.CallStatus.ANALYZING,
        call_metadata={"eval_started": True},
    )

    executor = TestExecutor(initialize_voice_service=False)
    executor.voice_service_manager = MagicMock()
    executor.system_voice_provider = SimpleNamespace(value="vapi")

    mock_phone_svc = MagicMock()
    with patch("simulate.services.test_executor.PhoneNumberService", mock_phone_svc):
        result = executor.cancel_test(test_execution_id=str(test_execution.id))

    assert result["success"] is True
    assert result["cancelled_calls"] == 2

    call_execution.refresh_from_db()
    call_execution_2.refresh_from_db()
    fresh_analyzing.refresh_from_db()
    test_execution.refresh_from_db()

    assert call_execution.status == CallExecution.CallStatus.CANCELLED
    assert "eval_only_rerun_id" not in call_execution.call_metadata
    assert "eval_only_prior_status" not in call_execution.call_metadata
    assert call_execution_2.status == CallExecution.CallStatus.CANCELLED
    assert fresh_analyzing.status == CallExecution.CallStatus.ANALYZING
    assert test_execution.status == TestExecution.ExecutionStatus.CANCELLED
    assert test_execution.execution_metadata == {
        "eval_only_rerun_claim": {"token": "keep"}
    }

    mock_phone_svc.release_phone_number.assert_called_once_with("phone-ongoing")
    executor.voice_service_manager.end_call.assert_called_once()


@pytest.mark.django_db(transaction=True)
def test_eval_only_owner_stamp_setting_gate_and_failed_terminate_abort(
    auth_client,
    run_test,
    test_execution,
    call_execution,
    organization,
):
    """Owner stamping is gated behind EVAL_ONLY_RERUN_OWNER_STAMP_ENABLED;
    when enabled, failed-terminate abort restores verdicts and blocks zombie
    activities, and workflow-id parsers accept -r2 suffixes while rejecting
    non-eval-only IDs."""
    from types import SimpleNamespace

    from asgiref.sync import async_to_sync

    from simulate.services.call_rerun import (
        EVAL_ONLY_CLAIM_KEY,
        EVAL_ONLY_PRIOR_STATUS_KEY,
        EVAL_ONLY_RERUN_ID_KEY,
        extract_eval_only_child_rerun_id,
        extract_eval_only_coordinator_rerun_id,
    )
    from simulate.temporal.activities.small import (
        persist_processing_skip_state,
        update_call_status,
    )
    from simulate.temporal.types.activities import (
        PersistProcessingSkipStateInput,
        UpdateCallStatusInput,
    )

    # Parser grammar checks (including -r2 relaunch suffix).
    sample_rid = "e1733000000000deadbeef"
    assert (
        extract_eval_only_child_rerun_id(
            f"call-exec-rerun-{call_execution.id}-{sample_rid}"
        )
        == sample_rid
    )
    assert (
        extract_eval_only_child_rerun_id(
            f"call-exec-rerun-{call_execution.id}-{sample_rid}-r2"
        )
        == sample_rid
    )
    assert (
        extract_eval_only_child_rerun_id(
            f"call-exec-rerun-{call_execution.id}-1733000000000"
        )
        is None
    )
    assert extract_eval_only_child_rerun_id("call-exec-rerun-123-eval") is None
    assert extract_eval_only_child_rerun_id("call-exec-rerun-123-eabc") is None
    assert (
        extract_eval_only_coordinator_rerun_id(
            f"rerun-coord-eval-{test_execution.id}-{sample_rid}"
        )
        == sample_rid
    )
    assert (
        extract_eval_only_coordinator_rerun_id(
            f"rerun-coord-eval-{test_execution.id}-eval"
        )
        is None
    )
    assert (
        extract_eval_only_coordinator_rerun_id(
            f"rerun-coord-eval-{test_execution.id}-eabc"
        )
        is None
    )

    url = f"/simulate/test-executions/{test_execution.id}/rerun-calls/"
    body = {
        "rerun_type": "eval_only",
        "call_execution_ids": [str(call_execution.id)],
    }

    # (a) Flag OFF: no eval_only_rerun_id stamp, no claim rerun_id, numeric dispatch.
    seen_flag_off: dict = {}

    def dispatch_flag_off(**kwargs):
        seen_flag_off["kwargs"] = kwargs
        call_execution.refresh_from_db()
        test_execution.refresh_from_db()
        seen_flag_off["call_meta"] = dict(call_execution.call_metadata or {})
        seen_flag_off["claim"] = dict(
            (test_execution.execution_metadata or {}).get(EVAL_ONLY_CLAIM_KEY) or {}
        )
        return {
            "workflow_id": f"rerun-coord-eval-{test_execution.id}-1733000000000",
            "rerun_id": "1733000000000",
            "merged": False,
        }

    with (
        override_settings(EVAL_ONLY_RERUN_OWNER_STAMP_ENABLED=False),
        patch(
            "simulate.temporal.client.rerun_call_executions",
            side_effect=dispatch_flag_off,
        ),
    ):
        resp_off = auth_client.post(url, body, format="json")

    assert resp_off.status_code == status.HTTP_200_OK
    assert EVAL_ONLY_RERUN_ID_KEY not in seen_flag_off["call_meta"]
    assert "rerun_id" not in seen_flag_off["claim"]
    assert seen_flag_off["kwargs"].get("rerun_id") is None

    # (b) Flag ON: stamps hyphen-free e<digit>... ID; cancel + failed terminate
    # restores verdicts + COMPLETED and blocks zombie skip/status activities.
    template = EvalTemplate.objects.create(
        name="Stamp Gate Template",
        config={"required_keys": ["conversation"]},
        organization=organization,
    )
    eval_cfg = SimulateEvalConfig.objects.create(
        name="Stamp Gate Eval",
        eval_template=template,
        run_test=run_test,
        mapping={"conversation": "transcript"},
        config={},
    )
    verdict = {"output": "Pass", "reason": "original"}
    TestExecution.objects.filter(id=test_execution.id).update(
        status=TestExecution.ExecutionStatus.COMPLETED,
        execution_metadata={},
    )
    CallExecution.objects.filter(id=call_execution.id).update(
        status=CallExecution.CallStatus.COMPLETED,
        eval_outputs={str(eval_cfg.id): dict(verdict)},
        call_metadata={"eval_started": True, "eval_completed": True},
    )

    seen_flag_on: dict = {}

    def dispatch_flag_on_then_cancel(**kwargs):
        rid = kwargs.get("rerun_id")
        seen_flag_on["rerun_id"] = rid
        call_execution.refresh_from_db()
        test_execution.refresh_from_db()
        seen_flag_on["call_meta"] = dict(call_execution.call_metadata or {})
        seen_flag_on["claim"] = dict(
            (test_execution.execution_metadata or {}).get(EVAL_ONLY_CLAIM_KEY) or {}
        )
        # Child enters ANALYZING, then user cancels run before Tx2 commits.
        CallExecution.objects.filter(id=call_execution.id).update(
            status=CallExecution.CallStatus.ANALYZING
        )
        TestExecution.objects.filter(id=test_execution.id).update(
            status=TestExecution.ExecutionStatus.CANCELLED
        )
        return {
            "workflow_id": f"rerun-coord-eval-{test_execution.id}-{rid}",
            "rerun_id": rid,
            "merged": False,
        }

    with (
        override_settings(EVAL_ONLY_RERUN_OWNER_STAMP_ENABLED=True),
        patch(
            "simulate.temporal.client.rerun_call_executions",
            side_effect=dispatch_flag_on_then_cancel,
        ),
        patch(
            "simulate.temporal.client.terminate_eval_only_rerun_workflow",
            return_value=False,
        ),
    ):
        resp_on = auth_client.post(url, body, format="json")

    assert resp_on.status_code == status.HTTP_200_OK
    stamped_rid = seen_flag_on["rerun_id"]
    assert isinstance(stamped_rid, str)
    assert stamped_rid.startswith("e") and stamped_rid[1].isdigit()
    assert "-" not in stamped_rid
    assert seen_flag_on["call_meta"][EVAL_ONLY_RERUN_ID_KEY] == stamped_rid
    assert (
        seen_flag_on["call_meta"][EVAL_ONLY_PRIOR_STATUS_KEY]
        == CallExecution.CallStatus.COMPLETED
    )
    assert seen_flag_on["claim"]["rerun_id"] == stamped_rid

    call_execution.refresh_from_db()
    assert call_execution.status == CallExecution.CallStatus.COMPLETED
    assert call_execution.eval_outputs == {str(eval_cfg.id): verdict}
    assert EVAL_ONLY_RERUN_ID_KEY not in call_execution.call_metadata

    # Zombie activities carrying the aborted rerun_id cannot overwrite restored state.
    zombie_wf = f"call-exec-rerun-{call_execution.id}-{stamped_rid}"
    with (
        patch("simulate.temporal.activities.small.close_old_connections"),
        patch(
            "temporalio.activity.info",
            return_value=SimpleNamespace(workflow_id=zombie_wf),
        ),
    ):
        async_to_sync(persist_processing_skip_state)(
            PersistProcessingSkipStateInput(
                call_id=str(call_execution.id),
                processing_skipped=True,
                processing_skip_reason="zombie failure",
                mark_eval_outputs_skipped=True,
            )
        )
        async_to_sync(update_call_status)(
            UpdateCallStatusInput(
                call_id=str(call_execution.id),
                status=CallExecution.CallStatus.FAILED,
                test_execution_id=str(test_execution.id),
            )
        )

    call_execution.refresh_from_db()
    assert call_execution.status == CallExecution.CallStatus.COMPLETED
    assert call_execution.eval_outputs == {str(eval_cfg.id): verdict}
    assert "processing_skipped" not in call_execution.call_metadata


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "active_kind",
    ["claim", "numeric_marker", "stamped_marker"],
)
def test_call_and_eval_returns_409_while_eval_only_claim_or_marker_active(
    active_kind,
    auth_client,
    run_test,
    test_execution,
    call_execution,
    user,
    organization,
):
    """CallExecutionRerunView, TestExecutionRerunView, and resume_native_voice_run
    all return 409 while an eval-only claim or rerun-coord-eval-* marker holds
    the run; dispatch failure during a concurrent eval-only rerun never flips
    TestExecution to terminal FAILED."""
    from simulate.services.call_rerun import EVAL_ONLY_CLAIM_KEY
    from simulate.services.hosted_harness import HostedHarnessError
    from simulate.services.native_run_budget import resume_native_voice_run
    from simulate.views.run_test import _record_call_and_eval_dispatch_locked

    if active_kind == "claim":
        exec_meta = {
            EVAL_ONLY_CLAIM_KEY: {
                "token": "live-claim",
                "claimed_at": timezone.now().isoformat(),
                "rerun_id": "e1733000000000deadbeef",
            }
        }
    elif active_kind == "numeric_marker":
        exec_meta = {
            "active_rerun_workflow_id": (
                f"rerun-coord-eval-{test_execution.id}-1733000000000"
            )
        }
    else:
        exec_meta = {
            "active_rerun_workflow_id": (
                f"rerun-coord-eval-{test_execution.id}-e1733000000000deadbeef"
            )
        }

    # Keep TestExecution status COMPLETED so the marker/claim itself is what blocks.
    test_execution.status = TestExecution.ExecutionStatus.COMPLETED
    test_execution.execution_metadata = dict(exec_meta)
    test_execution.save(update_fields=["status", "execution_metadata"])

    with (
        patch("simulate.views.run_test._voice_sim_gate_response", return_value=None),
        patch("simulate.views.run_test._hosted_execution_eligible", return_value=False),
        patch("simulate.temporal.client.rerun_call_executions") as mock_rerun,
    ):
        resp_single = auth_client.post(
            f"/simulate/test-executions/{test_execution.id}/rerun-calls/",
            {
                "rerun_type": "call_and_eval",
                "call_execution_ids": [str(call_execution.id)],
            },
            format="json",
        )
        resp_bulk = auth_client.post(
            f"/simulate/run-tests/{run_test.id}/rerun-test-executions/",
            {
                "rerun_type": "call_and_eval",
                "test_execution_ids": [str(test_execution.id)],
            },
            format="json",
        )

    assert resp_single.status_code == status.HTTP_409_CONFLICT
    assert resp_bulk.status_code == status.HTTP_409_CONFLICT
    mock_rerun.assert_not_called()
    assert CallExecutionSnapshot.objects.count() == 0

    with pytest.raises(HostedHarnessError) as exc_info:
        resume_native_voice_run(
            test_execution,
            user=user,
            organization=organization,
            create_rerun_call_execution=lambda _c: None,
        )
    assert exc_info.value.status_code == 409

    # Dispatch error during a concurrent eval-only rerun keeps EVALUATING intact.
    TestExecution.objects.filter(id=test_execution.id).update(
        status=TestExecution.ExecutionStatus.EVALUATING,
        picked_up_by_executor=True,
        execution_metadata=dict(exec_meta),
    )
    _record_call_and_eval_dispatch_locked(
        test_execution.id,
        dispatch_error_message="rpc timed out",
        workflow_id=None,
        merged=False,
    )
    test_execution.refresh_from_db()
    assert test_execution.status == TestExecution.ExecutionStatus.EVALUATING
    assert test_execution.picked_up_by_executor is True
    assert test_execution.execution_metadata["rerun_dispatch_failed"] == "rpc timed out"
    for key, val in exec_meta.items():
        assert test_execution.execution_metadata[key] == val


@pytest.mark.django_db(transaction=True)
def test_cancel_test_clears_active_rerun_workflow_id_allowing_call_and_eval_rerun(
    auth_client,
    test_execution,
    call_execution,
):
    """TestExecutor.cancel_test clears active_rerun_workflow_id (while keeping
    any eval_only_rerun_claim intact) so a subsequent call_and_eval rerun is
    not permanently blocked with HTTP 409."""
    from simulate.services.call_rerun import (
        EVAL_ONLY_CLAIM_KEY,
        EVAL_ONLY_PRIOR_STATUS_KEY,
        EVAL_ONLY_RERUN_ID_KEY,
    )
    from simulate.services.test_executor import TestExecutor

    rerun_id = "e1733000000000deadbeef"
    eval_only_wf = f"rerun-coord-eval-{test_execution.id}-{rerun_id}"
    test_execution.status = TestExecution.ExecutionStatus.EVALUATING
    test_execution.picked_up_by_executor = True
    test_execution.execution_metadata = {
        "active_rerun_workflow_id": eval_only_wf,
        "keep_key": "preserved",
    }
    test_execution.save(
        update_fields=["status", "picked_up_by_executor", "execution_metadata"]
    )
    call_execution.status = CallExecution.CallStatus.ANALYZING
    call_execution.call_metadata = {
        EVAL_ONLY_RERUN_ID_KEY: rerun_id,
        EVAL_ONLY_PRIOR_STATUS_KEY: CallExecution.CallStatus.COMPLETED,
    }
    call_execution.save(update_fields=["status", "call_metadata"])

    executor = TestExecutor(initialize_voice_service=False)
    cancel_result = executor.cancel_test(test_execution_id=str(test_execution.id))
    assert cancel_result["success"] is True

    test_execution.refresh_from_db()
    assert test_execution.status == TestExecution.ExecutionStatus.CANCELLED
    assert test_execution.picked_up_by_executor is False
    assert "active_rerun_workflow_id" not in test_execution.execution_metadata
    assert test_execution.execution_metadata["keep_key"] == "preserved"

    # A subsequent call_and_eval rerun succeeds (not 409).
    with (
        patch("simulate.views.run_test._voice_sim_gate_response", return_value=None),
        patch("simulate.views.run_test._hosted_execution_eligible", return_value=False),
        patch(
            "simulate.temporal.client.rerun_call_executions",
            return_value={
                "workflow_id": f"rerun-coord-{test_execution.id}-2000",
                "merged": False,
            },
        ) as mock_rerun,
    ):
        resp = auth_client.post(
            f"/simulate/test-executions/{test_execution.id}/rerun-calls/",
            {
                "rerun_type": "call_and_eval",
                "call_execution_ids": [str(call_execution.id)],
            },
            format="json",
        )

    assert resp.status_code == status.HTTP_200_OK
    mock_rerun.assert_called_once()

    # When both active_rerun_workflow_id and eval_only_rerun_claim exist,
    # cancel_test clears active_rerun_workflow_id while keeping the claim.
    claim_payload = {
        "token": "inflight-tok",
        "claimed_at": timezone.now().isoformat(),
        "rerun_id": rerun_id,
    }
    TestExecution.objects.filter(id=test_execution.id).update(
        status=TestExecution.ExecutionStatus.EVALUATING,
        execution_metadata={
            "active_rerun_workflow_id": eval_only_wf,
            EVAL_ONLY_CLAIM_KEY: claim_payload,
        },
    )
    executor.cancel_test(test_execution_id=str(test_execution.id))
    test_execution.refresh_from_db()
    assert test_execution.status == TestExecution.ExecutionStatus.CANCELLED
    assert "active_rerun_workflow_id" not in test_execution.execution_metadata
    assert test_execution.execution_metadata[EVAL_ONLY_CLAIM_KEY] == claim_payload


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("route_kind", ["single", "bulk"])
def test_call_and_eval_rerun_dispatch_advances_updated_at_for_stranded_sweep(
    auth_client,
    run_test,
    test_execution,
    call_execution,
    route_kind,
):
    """Dispatching a call_and_eval rerun on an old run advances
    TestExecution.updated_at, which sweep_stranded_test_executions reads as the
    run's latest start, and the sweep leaves the active rerun running."""
    from datetime import timedelta

    from simulate.services.stranded_runs_sweep import (
        _test_execution_latest_start,
        sweep_stranded_test_executions,
    )
    from simulate.views.run_test import _record_call_and_eval_dispatch_locked

    old_ts = timezone.now() - timedelta(hours=14)
    TestExecution.objects.filter(id=test_execution.id).update(
        status=TestExecution.ExecutionStatus.COMPLETED,
        picked_up_by_executor=False,
        created_at=old_ts,
        started_at=old_ts,
        updated_at=old_ts,
        execution_metadata={},
    )
    test_execution.refresh_from_db()
    assert test_execution.updated_at == old_ts

    wf_id = f"rerun-coord-{test_execution.id}-fresh"
    with (
        patch("simulate.views.run_test._voice_sim_gate_response", return_value=None),
        patch("simulate.views.run_test._hosted_execution_eligible", return_value=False),
        patch(
            "simulate.temporal.client.rerun_call_executions",
            return_value={"workflow_id": wf_id, "merged": False},
        ),
    ):
        if route_kind == "single":
            resp = auth_client.post(
                f"/simulate/test-executions/{test_execution.id}/rerun-calls/",
                {
                    "rerun_type": "call_and_eval",
                    "call_execution_ids": [str(call_execution.id)],
                },
                format="json",
            )
        else:
            resp = auth_client.post(
                f"/simulate/run-tests/{run_test.id}/rerun-test-executions/",
                {
                    "rerun_type": "call_and_eval",
                    "test_execution_ids": [str(test_execution.id)],
                },
                format="json",
            )

    assert resp.status_code == status.HTTP_200_OK
    test_execution.refresh_from_db()
    assert test_execution.status == TestExecution.ExecutionStatus.RUNNING
    assert test_execution.execution_metadata["active_rerun_workflow_id"] == wf_id
    assert test_execution.updated_at > old_ts + timedelta(hours=13)
    assert (
        _test_execution_latest_start(test_execution, test_execution.execution_metadata)
        == test_execution.updated_at
    )

    with (
        patch(
            "simulate.services.stranded_runs_sweep.workflow_running_by_id",
            return_value=True,
        ),
        patch(
            "simulate.services.stranded_runs_sweep.test_execution_workflow_running",
            return_value=False,
        ),
    ):
        sweep_counts = sweep_stranded_test_executions(
            now=timezone.now() + timedelta(minutes=10)
        )

    assert sweep_counts["failed"] == 0
    test_execution.refresh_from_db()
    assert test_execution.status == TestExecution.ExecutionStatus.RUNNING

    # Error branch also advances updated_at.
    TestExecution.objects.filter(id=test_execution.id).update(updated_at=old_ts)
    _record_call_and_eval_dispatch_locked(
        test_execution.id,
        dispatch_error_message="dispatch failed",
        workflow_id=None,
        merged=False,
    )
    test_execution.refresh_from_db()
    assert test_execution.status == TestExecution.ExecutionStatus.FAILED
    assert test_execution.updated_at > old_ts + timedelta(hours=13)
