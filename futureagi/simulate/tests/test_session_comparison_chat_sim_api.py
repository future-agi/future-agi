"""
API + view-level unit tests for session comparison chat simulation endpoint.

Endpoint:
GET /simulate/call-executions/<uuid:call_execution_id>/session-comparison/
"""

import uuid
from collections.abc import Iterator
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

import simulate.models.test_execution as test_execution_models
from accounts.models import Organization
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from model_hub.models.choices import DatasetSourceChoices
from model_hub.models.develop_dataset import Dataset, Row
from simulate.models import AgentDefinition, CallExecution, Scenarios
from simulate.models.chat_message import ChatMessageModel
from simulate.models.run_test import RunTest
from simulate.models.simulator_agent import SimulatorAgent
from simulate.utils.session_comparison import resolve_session_project_id
from simulate.views.session_comparison_chat_sim import SessionComparisonChatSimView
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.replay_session import ReplaySession, ReplayType
from tracer.models.trace import Trace
from tracer.models.trace_session import TraceSession, TraceSessionOverlay

# ============================================================================
# Fixtures (minimal graph to satisfy view + session_comparison utils)
# ============================================================================


@pytest.fixture
def agent_definition_text(db, organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="Session Comparison Chat Agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        contact_number="+1234567890",
        inbound=True,
        description="Agent for session comparison tests",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.fixture
def simulator_agent(db, organization, workspace):
    return SimulatorAgent.objects.create(
        name="Session Comparison Simulator",
        prompt="You are a simulator agent.",
        voice_provider="openai",
        voice_name="alloy",
        model="gpt-4o-mini",
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def dataset(db, organization, user, workspace):
    return Dataset.no_workspace_objects.create(
        name="Session Comparison Dataset",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.SCENARIO.value,
    )


@pytest.fixture
def scenario(
    db, organization, workspace, dataset, agent_definition_text, simulator_agent
):
    return Scenarios.objects.create(
        name="Session Comparison Scenario",
        description="Scenario for session comparison",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        agent_definition=agent_definition_text,
        simulator_agent=simulator_agent,
    )


@pytest.fixture
def run_test(
    db, organization, workspace, agent_definition_text, simulator_agent, scenario
):
    run_test = RunTest.objects.create(
        name="Session Comparison Run",
        description="Run for session comparison tests",
        agent_definition=agent_definition_text,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    return run_test


@pytest.fixture
def test_execution(db, organization, workspace, run_test, agent_definition_text):
    return test_execution_models.TestExecution.objects.create(
        run_test=run_test,
        status=test_execution_models.TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=1,
        agent_definition=agent_definition_text,
    )


@pytest.fixture
def tracer_project(db, organization, workspace, user):
    return Project.objects.create(
        organization=organization,
        workspace=workspace,
        user=user,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        name=f"Session Comparison Project {uuid.uuid4()}",
        trace_type="observe",
    )


@pytest.fixture
def session_id() -> str:
    return str(uuid.uuid4())


@pytest.fixture
def trace_session(db, tracer_project, session_id):
    return TraceSession.objects.create(id=uuid.UUID(session_id), project=tracer_project)


@pytest.fixture
def base_trace(db, tracer_project, trace_session):
    return Trace.objects.create(
        project=tracer_project,
        session=trace_session,
        input="hello",
        output="hi there",
        metadata={},
        name="test-trace",
    )


@pytest.fixture
def observation_spans(db, tracer_project, base_trace):
    start = timezone.now() - timedelta(seconds=10)
    end = timezone.now()

    # At least one span is required to compute start/end, tokens, and tools_count.
    ObservationSpan.objects.create(
        id=f"span-{uuid.uuid4()}",
        project=tracer_project,
        trace=base_trace,
        name="conversation",
        observation_type="conversation",
        start_time=start,
        end_time=end,
        total_tokens=100,
    )
    ObservationSpan.objects.create(
        id=f"span-{uuid.uuid4()}",
        project=tracer_project,
        trace=base_trace,
        name="tool-call",
        observation_type="tool",
        start_time=start,
        end_time=end,
        total_tokens=0,
    )


@pytest.fixture
def dataset_row(db, dataset, session_id):
    # View expects Row.metadata["session_id"].
    return Row.objects.create(
        dataset=dataset,
        order=0,
        metadata={"session_id": session_id},
    )


@pytest.fixture
def completed_text_call_execution(
    db,
    test_execution,
    scenario,
    organization,
    workspace,
    dataset_row,
):
    return CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        phone_number="+1234567890",
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        call_metadata={},
        row_id=dataset_row.id,
        conversation_metrics_data={
            "avg_latency_ms": 5000,
            "output_tokens": 30,
            "total_tokens": 50,
            "turn_count": 1,
        },
    )


@pytest.fixture
def assistant_chat_message(db, completed_text_call_execution, organization, workspace):
    # Adds tool_calls in content to exercise tools_count calculation.
    return ChatMessageModel.objects.create(
        call_execution=completed_text_call_execution,
        role=ChatMessageModel.RoleChoices.ASSISTANT,
        messages=["hi there"],
        content=[
            {
                "role": "assistant",
                "content": "hi there",
                "tool_calls": [{"id": "tool_1"}, {"id": "tool_2"}],
            }
        ],
        session_id="vapi-session-123",
        organization=organization,
        workspace=workspace,
        tool_calls=[{"id": "tool_1"}, {"id": "tool_2"}],
    )


@pytest.fixture
def session_reader(session_id: str) -> Iterator[MagicMock]:
    with patch("tracer.services.trajectdb.span_reader.get_reader") as get_reader:
        reader = get_reader.return_value.__enter__.return_value
        end = timezone.now()
        reader.aggregate_by_session_ids.return_value = {
            session_id: {
                "start_time": end - timedelta(seconds=10),
                "end_time": end,
                "tokens": 100,
                "traces_count": 1,
                "span_count": 2,
                "cost": 0.0,
            }
        }
        reader.remap_groups.return_value = {}
        reader.count_with_filters.return_value = 2
        yield reader


# ============================================================================
# Integration tests (DB + endpoint wiring)
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestSessionComparisonChatSimAPI:
    def test_success(
        self,
        auth_client,
        completed_text_call_execution,
        dataset_row,
        base_trace,
        observation_spans,
        assistant_chat_message,
        trace_session,
        session_reader,
    ):
        call_id = completed_text_call_execution.pk
        url = f"/simulate/call-executions/{call_id}/session-comparison/"
        response = auth_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["status"] is True
        assert "comparison_metrics" in data["result"]
        assert "comparison_transcripts" in data["result"]
        session_id = str(trace_session.id)
        project_id = str(trace_session.project_id)
        session_reader.aggregate_by_session_ids.assert_called_once_with(
            [session_id],
            project_id=project_id,
        )
        session_reader.count_with_filters.assert_called_once_with(
            session_id=session_id,
            observation_type="tool",
            project_id=project_id,
        )

        metrics = data["result"]["comparison_metrics"]
        assert isinstance(metrics, list)
        # Should include some metrics (duration/turn_count/tokens/tools_count)
        assert any(m["metric"] == "duration" for m in metrics)

        transcripts = data["result"]["comparison_transcripts"]
        assert "base_session_transcripts" in transcripts
        assert "comparison_call_transcripts" in transcripts
        assert isinstance(transcripts["base_session_transcripts"], list)
        assert isinstance(transcripts["comparison_call_transcripts"], list)

    def test_chat_replay_compares_intent_only_row_in_source_project(
        self,
        auth_client,
        completed_text_call_execution,
        dataset_row,
        base_trace,
        session_reader,
    ):
        session_id = str(base_trace.session_id)
        project_id = str(base_trace.project_id)
        dataset_row.metadata = {"intent_id": session_id}
        dataset_row.save(update_fields=["metadata"])
        call_id = completed_text_call_execution.pk
        url = f"/simulate/call-executions/{call_id}/session-comparison/"

        response = auth_client.get(url)
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["result"] == "No session ID found for comparison"
        session_reader.aggregate_by_session_ids.assert_not_called()

        scenario = completed_text_call_execution.scenario
        scenario.metadata = {"created_from": "replay_session", "project_id": project_id}
        scenario.save(update_fields=["metadata"])
        response = auth_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        baseline = result["comparison_transcripts"]["base_session_transcripts"]
        assert [item["messages"] for item in baseline] == [["hello"], ["hi there"]]
        metrics = result["comparison_metrics"]
        tokens = next(m for m in metrics if m["metric"] == "tokens")
        assert tokens["change"] == -50
        session_reader.aggregate_by_session_ids.assert_called_once_with(
            [session_id], project_id=project_id
        )

    @pytest.mark.parametrize("link", ["linked", "regenerated"])
    def test_chat_trace_replay_rejects_trace_intent_as_session(
        self,
        auth_client,
        completed_text_call_execution,
        dataset_row,
        base_trace,
        session_reader,
        link,
    ):
        trace_id = str(base_trace.pk)
        assert trace_id != str(base_trace.session_id)
        dataset_row.metadata = {"intent_id": trace_id}
        dataset_row.save(update_fields=["metadata"])
        scenario = completed_text_call_execution.scenario
        scenario.metadata = {
            "created_from": "replay_session",
            "project_id": str(base_trace.project_id),
        }
        scenario.save(update_fields=["metadata"])
        replay = ReplaySession.objects.create(
            project=base_trace.project,
            scenario=scenario,
            replay_type=ReplayType.TRACE,
            ids=[trace_id],
        )
        if link == "regenerated":
            # Generating again moves the trace replay to a new scenario, so the
            # call's scenario keeps its replay marker but no trace replay link.
            replay.scenario = Scenarios.objects.create(
                name="Second replay scenario",
                source="Session Replay",
                organization=scenario.organization,
                workspace=scenario.workspace,
                metadata=scenario.metadata,
            )
            replay.save(update_fields=["scenario"])

        call_id = completed_text_call_execution.pk
        url = f"/simulate/call-executions/{call_id}/session-comparison/"
        response = auth_client.get(url)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["result"] == "No session ID found for comparison"
        session_reader.aggregate_by_session_ids.assert_not_called()
        session_reader.count_with_filters.assert_not_called()

    def test_chat_trace_replay_excludes_valid_session_intent_distinct_from_no_session(
        self,
        auth_client,
        completed_text_call_execution,
        dataset_row,
        trace_session,
        base_trace,
        observation_spans,
        assistant_chat_message,
        session_id,
        session_reader,
    ):
        # Even when intent_id matches a real TraceSession with ClickHouse data,
        # a trace-replay link must exclude intent_id before session lookup
        # (returning 400 without querying ClickHouse); switching the same link
        # to a session replay succeeds with 200, proving the 400 came from the
        # trace-replay exclusion rather than missing session data.
        dataset_row.metadata = {"intent_id": session_id}
        dataset_row.save(update_fields=["metadata"])
        scenario = completed_text_call_execution.scenario
        scenario.metadata = {
            "created_from": "replay_session",
            "project_id": str(base_trace.project_id),
        }
        scenario.save(update_fields=["metadata"])
        replay = ReplaySession.objects.create(
            project=base_trace.project,
            scenario=scenario,
            replay_type=ReplayType.TRACE,
            ids=[session_id],
        )

        call_id = completed_text_call_execution.pk
        url = f"/simulate/call-executions/{call_id}/session-comparison/"
        refused = auth_client.get(url)

        assert refused.status_code == status.HTTP_400_BAD_REQUEST
        assert refused.json()["result"] == "No session ID found for comparison"
        session_reader.aggregate_by_session_ids.assert_not_called()

        replay.replay_type = ReplayType.SESSION
        replay.save(update_fields=["replay_type"])
        allowed = auth_client.get(url)

        assert allowed.status_code == status.HTTP_200_OK
        session_reader.aggregate_by_session_ids.assert_called_once()

    def test_chat_all_sessions_replay_rejects_intent_without_session_data(
        self,
        auth_client,
        completed_text_call_execution,
        dataset_row,
        base_trace,
        session_reader,
    ):
        # A session replay over voice traces keys its rows by trace ID, and a
        # replay of all sessions resolves the project for any intent ID.
        trace_id = str(base_trace.pk)
        project_id = str(base_trace.project_id)
        dataset_row.metadata = {"intent_id": trace_id}
        dataset_row.save(update_fields=["metadata"])
        scenario = completed_text_call_execution.scenario
        scenario.metadata = {"created_from": "replay_session", "project_id": project_id}
        scenario.save(update_fields=["metadata"])
        ReplaySession.objects.create(
            project=base_trace.project,
            scenario=scenario,
            replay_type=ReplayType.SESSION,
            select_all=True,
        )

        call_id = completed_text_call_execution.pk
        url = f"/simulate/call-executions/{call_id}/session-comparison/"
        response = auth_client.get(url)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["result"] == "No session ID found for comparison"
        session_reader.aggregate_by_session_ids.assert_called_once_with(
            [trace_id], project_id=project_id
        )

    @pytest.mark.parametrize(
        "binding",
        ["trace", "replay", "all_sessions", "scenario_only"],
    )
    def test_success_without_session_row(
        self,
        auth_client,
        completed_text_call_execution,
        tracer_project,
        run_test,
        session_id,
        session_reader,
        binding,
    ):
        assert not TraceSession.all_objects.filter(pk=session_id).exists()
        other_project = Project.objects.create(
            name="Second comparison project",
            organization=Organization.objects.create(name="Second organization"),
            model_type=tracer_project.model_type,
            trace_type=tracer_project.trace_type,
        )
        Trace.objects.create(
            project=other_project,
            session_id=session_id,
            input="question",
            output="no",
        )
        if binding == "trace":
            Trace.objects.create(
                project=tracer_project,
                session_id=session_id,
                input="hi",
                output="yes",
            )
            expected_messages = [["hi"], ["yes"]]
        else:
            ReplaySession.objects.create(
                project=tracer_project,
                run_test=None if binding == "scenario_only" else run_test,
                scenario_id=completed_text_call_execution.scenario_id,
                replay_type=ReplayType.SESSION,
                ids=[] if binding == "all_sessions" else [session_id],
                select_all=binding == "all_sessions",
            )
            expected_messages = []

        call_id = completed_text_call_execution.pk
        url = f"/simulate/call-executions/{call_id}/session-comparison/"
        response = auth_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        metrics = result["comparison_metrics"]
        tokens = next(m for m in metrics if m["metric"] == "tokens")
        assert tokens["change"] == -50
        baseline = result["comparison_transcripts"]["base_session_transcripts"]
        assert [message["messages"] for message in baseline] == expected_messages
        project_id = str(tracer_project.pk)
        session_reader.aggregate_by_session_ids.assert_called_once_with(
            [session_id],
            project_id=project_id,
        )
        session_reader.count_with_filters.assert_called_once_with(
            session_id=session_id,
            observation_type="tool",
            project_id=project_id,
        )

    @pytest.mark.parametrize("binding", ["trace", "replay"])
    def test_session_overlay_deletion_closes_baseline_reads(
        self,
        auth_client,
        completed_text_call_execution,
        tracer_project,
        session_id,
        session_reader,
        binding,
    ):
        assert not TraceSession.all_objects.filter(pk=session_id).exists()
        if binding == "trace":
            Trace.objects.create(project=tracer_project, session_id=session_id)
        else:
            ReplaySession.objects.create(
                project=tracer_project,
                scenario=completed_text_call_execution.scenario,
                replay_type=ReplayType.SESSION,
                ids=[session_id],
            )
        overlay = TraceSessionOverlay.objects.create(
            trace_session_id=session_id,
            project_id=tracer_project.pk,
            bookmarked=True,
        )
        call_id = completed_text_call_execution.pk
        url = f"/simulate/call-executions/{call_id}/session-comparison/"
        assert auth_client.get(url).status_code == status.HTTP_200_OK
        session_reader.aggregate_by_session_ids.assert_called_once_with(
            [session_id],
            project_id=str(tracer_project.pk),
        )

        overlay.delete()
        with patch("tracer.services.trajectdb.span_reader.get_reader") as get_reader:
            response = auth_client.get(url)

        assert response.json()["status"] is False
        get_reader.assert_not_called()

    def test_call_keeps_its_source_project_after_replay_regeneration(
        self,
        auth_client,
        completed_text_call_execution,
        tracer_project,
        session_id,
        session_reader,
    ):
        scenario = completed_text_call_execution.scenario
        scenario.metadata = {
            "created_from": "replay_session",
            "project_id": str(tracer_project.pk),
        }
        scenario.save(update_fields=["metadata"])
        replay = ReplaySession.objects.create(
            project=tracer_project,
            scenario=scenario,
            replay_type=ReplayType.SESSION,
            ids=[session_id],
        )
        replay.scenario = Scenarios.objects.create(
            name="Second replay scenario",
            source="Session Replay",
            organization=scenario.organization,
            workspace=scenario.workspace,
            metadata=scenario.metadata,
        )
        replay.save(update_fields=["scenario"])
        other_project = Project.objects.create(
            name="Second comparison project",
            organization=scenario.organization,
            workspace=scenario.workspace,
            model_type=tracer_project.model_type,
            trace_type=tracer_project.trace_type,
        )
        for project in (tracer_project, other_project):
            Trace.objects.create(project=project, session_id=session_id)

        call_id = completed_text_call_execution.pk
        url = f"/simulate/call-executions/{call_id}/session-comparison/"
        assert auth_client.get(url).status_code == status.HTTP_200_OK
        session_reader.aggregate_by_session_ids.assert_called_once_with(
            [session_id],
            project_id=str(tracer_project.pk),
        )

        tracer_project.delete()
        with patch("tracer.services.trajectdb.span_reader.get_reader") as get_reader:
            response = auth_client.get(url)

        assert response.json()["status"] is False
        get_reader.assert_not_called()

    def test_select_all_replay_applies_only_to_its_scenario(
        self,
        auth_client,
        completed_text_call_execution,
        run_test,
        tracer_project,
        session_id,
        session_reader,
    ):
        assert not TraceSession.all_objects.filter(pk=session_id).exists()
        other_scenario = Scenarios.objects.create(
            name="Replay scenario",
            source="test",
            organization=run_test.organization,
            workspace=run_test.workspace,
        )
        run_test.scenarios.add(other_scenario)
        replay_project = Project.objects.create(
            name="Replay project",
            organization=run_test.organization,
            workspace=run_test.workspace,
            model_type=tracer_project.model_type,
            trace_type=tracer_project.trace_type,
        )
        ReplaySession.objects.create(
            project=replay_project,
            scenario=other_scenario,
            run_test=run_test,
            replay_type=ReplayType.SESSION,
            select_all=True,
        )
        Trace.objects.create(
            project=tracer_project,
            session_id=session_id,
            input="question",
            output="answer",
        )

        call_id = completed_text_call_execution.pk
        url = f"/simulate/call-executions/{call_id}/session-comparison/"
        response = auth_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        transcripts = response.json()["result"]["comparison_transcripts"]
        baseline = transcripts["base_session_transcripts"]
        assert [item["messages"] for item in baseline] == [["question"], ["answer"]]
        project_id = str(tracer_project.pk)
        session_reader.aggregate_by_session_ids.assert_called_once_with(
            [session_id],
            project_id=project_id,
        )
        session_reader.count_with_filters.assert_called_once_with(
            session_id=session_id,
            observation_type="tool",
            project_id=project_id,
        )

    @pytest.mark.parametrize(
        "binding",
        [
            "foreign_replay",
            "deleted_replay_project",
            "reassigned_deleted_project",
            "ambiguous_traces",
        ],
    )
    def test_metrics_require_one_authorized_project(
        self,
        auth_client,
        completed_text_call_execution,
        tracer_project,
        session_id,
        run_test,
        binding,
    ):
        org = tracer_project.organization
        if binding == "foreign_replay":
            org = Organization.objects.create(name="Second organization")
        second_project = Project.objects.create(
            name="Second comparison project",
            organization=org,
            model_type=tracer_project.model_type,
            trace_type=tracer_project.trace_type,
        )
        Trace.objects.create(project=tracer_project, session_id=session_id)
        Trace.objects.create(project=second_project, session_id=session_id)
        if binding != "ambiguous_traces":
            replay = ReplaySession.objects.create(
                project=second_project,
                run_test=run_test,
                scenario_id=completed_text_call_execution.scenario_id,
                replay_type=ReplayType.SESSION,
                ids=[session_id],
            )
            if binding == "reassigned_deleted_project":
                next_run = RunTest.objects.create(
                    name="Second replay run",
                    organization=org,
                    workspace=run_test.workspace,
                    agent_definition=run_test.agent_definition,
                )
                next_run.scenarios.add(completed_text_call_execution.scenario)
                replay.run_test = next_run
                replay.save(update_fields=["run_test"])
            if binding in {"deleted_replay_project", "reassigned_deleted_project"}:
                second_project.delete()

        call_id = completed_text_call_execution.pk
        url = f"/simulate/call-executions/{call_id}/session-comparison/"
        with patch("tracer.services.trajectdb.span_reader.get_reader") as get_reader:
            response = auth_client.get(url)

        assert response.json()["status"] is False
        get_reader.assert_not_called()

    @pytest.mark.parametrize("binding", ["replay", "trace"])
    def test_baseline_requires_workspace_access(
        self,
        auth_client,
        completed_text_call_execution,
        tracer_project,
        run_test,
        session_id,
        session_reader,
        user,
        binding,
    ):
        org = run_test.organization
        membership = user.get_membership(org)
        membership.role = OrganizationRoles.MEMBER
        membership.level = Level.MEMBER
        membership.save(update_fields=["role", "level"])
        other_workspace = Workspace.objects.create(
            name="Second workspace",
            created_by=user,
            organization=org,
        )
        assert user.can_access_workspace(run_test.workspace)
        assert not user.can_access_workspace(other_workspace)
        other_project = Project.objects.create(
            name="Second comparison project",
            organization=org,
            workspace=other_workspace,
            model_type=tracer_project.model_type,
            trace_type=tracer_project.trace_type,
        )
        session_uuid = uuid.UUID(session_id)
        Trace.objects.create(project=other_project, session_id=session_uuid)
        if binding == "replay":
            ReplaySession.objects.create(
                project=other_project,
                scenario=completed_text_call_execution.scenario,
                run_test=run_test,
                replay_type=ReplayType.SESSION,
                ids=[session_id],
            )
            Trace.objects.create(project=tracer_project, session_id=session_uuid)

        call_id = completed_text_call_execution.pk
        url = f"/simulate/call-executions/{call_id}/session-comparison/"
        with patch("tracer.services.trajectdb.span_reader.get_reader") as get_reader:
            response = auth_client.get(url)

        assert response.json()["status"] is False
        get_reader.assert_not_called()

        other_project.workspace = run_test.workspace
        other_project.save(update_fields=["workspace"])
        assert auth_client.get(url).status_code == status.HTTP_200_OK
        session_reader.aggregate_by_session_ids.assert_called_once_with(
            [session_id],
            project_id=str(other_project.pk),
        )

    def test_call_in_another_workspace_is_not_found(
        self,
        auth_client,
        completed_text_call_execution,
        run_test,
        session_reader,
        user,
    ):
        other_workspace = Workspace.objects.create(
            name="Second workspace",
            created_by=user,
            organization=run_test.organization,
        )
        run_test.workspace = other_workspace
        run_test.save(update_fields=["workspace"])

        call_id = completed_text_call_execution.pk
        url = f"/simulate/call-executions/{call_id}/session-comparison/"
        response = auth_client.get(url)

        assert response.json()["status"] is False
        session_reader.aggregate_by_session_ids.assert_not_called()

    def test_unauthenticated(self, api_client, completed_text_call_execution):
        response = api_client.get(
            f"/simulate/call-executions/{completed_text_call_execution.id}/session-comparison/"
        )
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_bad_request_when_voice_execution_has_no_replay_baseline(
        self, auth_client, completed_text_call_execution
    ):
        completed_text_call_execution.simulation_call_type = (
            CallExecution.SimulationCallType.VOICE
        )
        completed_text_call_execution.save()

        response = auth_client.get(
            f"/simulate/call-executions/{completed_text_call_execution.id}/session-comparison/"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        data = response.json()
        assert data["status"] is False
        assert data["result"] == "Comparison is only available for replay sessions"

    def test_bad_request_when_call_execution_not_completed(
        self, auth_client, completed_text_call_execution
    ):
        completed_text_call_execution.status = CallExecution.CallStatus.ONGOING
        completed_text_call_execution.save()

        response = auth_client.get(
            f"/simulate/call-executions/{completed_text_call_execution.id}/session-comparison/"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        data = response.json()
        assert data["status"] is False
        assert data["result"] == "Call execution is not completed yet"

    def test_bad_request_when_row_id_missing(
        self, auth_client, completed_text_call_execution
    ):
        completed_text_call_execution.row_id = None
        completed_text_call_execution.save()

        response = auth_client.get(
            f"/simulate/call-executions/{completed_text_call_execution.id}/session-comparison/"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        data = response.json()
        assert data["status"] is False
        assert data["result"] == "Row ID is not associated which is required"

    def test_bad_request_when_session_id_missing(
        self, auth_client, completed_text_call_execution, dataset_row
    ):
        dataset_row.metadata = {}
        dataset_row.save()

        response = auth_client.get(
            f"/simulate/call-executions/{completed_text_call_execution.id}/session-comparison/"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        data = response.json()
        assert data["status"] is False
        assert data["result"] == "No session ID found for comparison"


@pytest.mark.integration
@pytest.mark.django_db
@pytest.mark.parametrize(
    "case",
    [
        "missing_org",
        "other_org",
        "missing_session",
        "invalid_session",
        "source_project_missing",
    ],
)
def test_session_metrics_require_a_session_in_scope(
    trace_session, scenario, organization, workspace, user, case
):
    session_id = str(trace_session.id)
    if case == "missing_org":
        organization = None
    elif case == "other_org":
        organization = Organization.objects.create(name="Second organization")
    elif case == "invalid_session":
        session_id = "not-a-session-uuid"
    elif case == "source_project_missing":
        # A replay scenario without a recorded source project has no project.
        scenario.metadata = {"created_from": "replay_session"}
        scenario.save(update_fields=["metadata"])
    else:
        session_id = str(uuid.uuid4())

    with (
        patch("tracer.services.trajectdb.span_reader.get_reader") as reader,
        pytest.raises(ValueError, match="Session not found in organization scope"),
    ):
        resolve_session_project_id(
            session_id,
            organization=organization,
            workspace=workspace,
            user=user,
            scenario_id=scenario.pk,
        )
    reader.assert_not_called()


# ============================================================================
# Session project without a workspace (organization-wide callers)
# ============================================================================

SCOPE_ERROR = "Session not found in organization scope"


def _set_organization_role(user, organization, role, level):
    membership = user.get_membership(organization)
    membership.role = role
    membership.level = level
    membership.save(update_fields=["role", "level"])


def _assert_out_of_scope(session_id, **scope):
    with (
        patch("tracer.services.trajectdb.span_reader.get_reader") as reader,
        pytest.raises(ValueError, match=SCOPE_ERROR) as excinfo,
    ):
        resolve_session_project_id(session_id, **scope)
    assert str(excinfo.value) == SCOPE_ERROR
    reader.assert_not_called()


def _compare_without_workspace(
    call_execution, session_id, organization, user, *, expect_resolve=True
):
    """Call the comparison view with a request that names no workspace."""
    request = APIRequestFactory().get(
        f"/simulate/call-executions/{call_execution.pk}/session-comparison/"
    )
    request.organization = organization
    request.workspace = None
    force_authenticate(request, user=user)
    with patch(
        "simulate.views.session_comparison_chat_sim.resolve_session_project_id",
        wraps=resolve_session_project_id,
    ) as resolve:
        response = SessionComparisonChatSimView.as_view()(
            request, call_execution_id=call_execution.pk
        )
    if expect_resolve:
        resolve.assert_called_once_with(
            session_id,
            organization=organization,
            workspace=None,
            user=user,
            scenario_id=call_execution.scenario_id,
        )
    else:
        resolve.assert_not_called()
    return response


@pytest.mark.integration
@pytest.mark.django_db
@pytest.mark.parametrize(
    ("role", "level"),
    [
        pytest.param(OrganizationRoles.ADMIN, Level.ADMIN, id="admin"),
        pytest.param(OrganizationRoles.OWNER, Level.OWNER, id="owner"),
    ],
)
def test_session_project_without_workspace_for_organization_admins(
    trace_session, tracer_project, scenario, organization, workspace, user, role, level
):
    _set_organization_role(user, organization, role, level)
    assert user.can_access_organization(organization)
    assert user.has_global_workspace_access(organization)

    project_id = resolve_session_project_id(
        str(trace_session.id),
        organization=organization,
        workspace=None,
        user=user,
        scenario_id=scenario.pk,
    )

    assert project_id == str(tracer_project.pk)


@pytest.mark.integration
@pytest.mark.django_db
def test_session_project_without_workspace_refuses_organization_member(
    trace_session, tracer_project, scenario, organization, workspace, user
):
    _set_organization_role(user, organization, OrganizationRoles.MEMBER, Level.MEMBER)
    assert user.can_access_organization(organization)
    assert not user.has_global_workspace_access(organization)
    session_id = str(trace_session.id)
    scope = {"organization": organization, "user": user, "scenario_id": scenario.pk}

    # The member reads the session through a workspace it belongs to.
    project_id = resolve_session_project_id(session_id, workspace=workspace, **scope)
    assert project_id == str(tracer_project.pk)

    _assert_out_of_scope(session_id, workspace=None, **scope)


@pytest.mark.integration
@pytest.mark.django_db
def test_comparison_without_workspace_reads_no_session_data_for_member(
    completed_text_call_execution,
    trace_session,
    tracer_project,
    organization,
    workspace,
    user,
    session_reader,
):
    session_id = str(trace_session.id)
    call_execution = completed_text_call_execution

    _set_organization_role(user, organization, OrganizationRoles.OWNER, Level.OWNER)
    response = _compare_without_workspace(
        call_execution, session_id, organization, user
    )
    assert response.status_code == status.HTTP_200_OK
    assert response.data["status"] is True
    session_reader.aggregate_by_session_ids.assert_called_once_with(
        [session_id],
        project_id=str(tracer_project.pk),
    )

    _set_organization_role(user, organization, OrganizationRoles.MEMBER, Level.MEMBER)
    with (
        patch("tracer.services.trajectdb.span_reader.get_reader") as get_reader,
        patch(
            "simulate.views.session_comparison_chat_sim.fetch_comparison_transcripts"
        ) as transcripts,
    ):
        response = _compare_without_workspace(
            call_execution, session_id, organization, user, expect_resolve=False
        )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.data["status"] is False
    get_reader.assert_not_called()
    transcripts.assert_not_called()


@pytest.mark.integration
@pytest.mark.django_db
@pytest.mark.parametrize(
    ("field", "value"),
    [
        pytest.param("is_active", False, id="inactive_workspace"),
        pytest.param("deleted", True, id="deleted_workspace"),
    ],
)
def test_session_project_requires_an_active_workspace(
    trace_session, tracer_project, scenario, organization, workspace, user, field, value
):
    _set_organization_role(user, organization, OrganizationRoles.OWNER, Level.OWNER)
    session_id = str(trace_session.id)
    scope = {"organization": organization, "user": user, "scenario_id": scenario.pk}
    for named in (workspace, None):
        project_id = resolve_session_project_id(session_id, workspace=named, **scope)
        assert project_id == str(tracer_project.pk)

    setattr(workspace, field, value)
    workspace.save(update_fields=[field])

    # The workspace itself is refused when named.
    _assert_out_of_scope(session_id, workspace=workspace, **scope)
    # Without a workspace, its projects are out of scope.
    _assert_out_of_scope(session_id, workspace=None, **scope)


# ============================================================================
# View-level unit tests (mock dependencies, focus on branching)
# ============================================================================


@pytest.mark.unit
class TestSessionComparisonChatSimViewUnit:
    def test_get_success_calls_comparison_helpers(self, user, workspace):
        factory = APIRequestFactory()
        request = factory.get("/simulate/call-executions/x/session-comparison/")
        request.workspace = workspace
        request.organization = workspace.organization
        force_authenticate(request, user=user)

        call_exec_id = uuid.uuid4()
        row_id = uuid.uuid4()

        fake_call_exec = SimpleNamespace(
            id=call_exec_id,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            status=CallExecution.CallStatus.COMPLETED,
            row_id=row_id,
            scenario_id=uuid.uuid4(),
        )
        fake_row = SimpleNamespace(metadata={"session_id": "session-123"})

        with (
            patch(
                "simulate.views.session_comparison_chat_sim.get_object_or_404"
            ) as mock_get_obj,
            patch(
                "simulate.views.session_comparison_chat_sim.resolve_session_project_id"
            ) as mock_project,
            patch(
                "simulate.views.session_comparison_chat_sim.fetch_comparison_metrics"
            ) as mock_metrics,
            patch(
                "simulate.views.session_comparison_chat_sim.fetch_comparison_transcripts"
            ) as mock_transcripts,
        ):
            mock_get_obj.side_effect = [fake_call_exec, fake_row]
            mock_metrics.return_value = [{"metric": "duration", "value": 1}]
            mock_transcripts.return_value = {
                "base_session_transcripts": [],
                "comparison_call_transcripts": [],
            }

            response = SessionComparisonChatSimView.as_view()(
                request, call_execution_id=call_exec_id
            )

        assert response.status_code == status.HTTP_200_OK
        data = response.data
        assert data["status"] is True
        assert "comparison_metrics" in data["result"]
        assert "comparison_transcripts" in data["result"]
        mock_project.assert_called_once_with(
            "session-123",
            organization=workspace.organization,
            workspace=workspace,
            user=user,
            scenario_id=fake_call_exec.scenario_id,
        )
        project_id = mock_project.return_value
        mock_metrics.assert_called_once_with(
            fake_call_exec, "session-123", project_id=project_id
        )
        mock_transcripts.assert_called_once_with(
            fake_call_exec, "session-123", project_id=project_id
        )

    def test_get_voice_execution_returns_recordings(self, user):
        """Voice call executions are supported and include comparison_recordings."""
        factory = APIRequestFactory()
        request = factory.get("/simulate/call-executions/x/session-comparison/")
        force_authenticate(request, user=user)

        call_exec_id = uuid.uuid4()
        row_id = uuid.uuid4()
        fake_call_exec = SimpleNamespace(
            id=call_exec_id,
            simulation_call_type=CallExecution.SimulationCallType.VOICE,
            status=CallExecution.CallStatus.COMPLETED,
            row_id=row_id,
        )
        fake_row = SimpleNamespace(metadata={"trace_id": "trace-456"})

        with (
            patch(
                "simulate.views.session_comparison_chat_sim.get_object_or_404"
            ) as mock_get_obj,
            patch(
                "simulate.views.session_comparison_chat_sim.fetch_voice_trace_comparison_metrics"
            ) as mock_metrics,
            patch(
                "simulate.views.session_comparison_chat_sim.fetch_voice_trace_comparison_transcripts"
            ) as mock_transcripts,
            patch(
                "simulate.views.session_comparison_chat_sim.fetch_comparison_recordings"
            ) as mock_recordings,
            patch(
                "simulate.views.session_comparison_chat_sim.fetch_voice_conversation_span"
            ) as mock_span,
        ):
            mock_get_obj.side_effect = [fake_call_exec, fake_row]
            mock_span.return_value = object()
            mock_metrics.return_value = [{"metric": "duration", "value": 3}]
            mock_transcripts.return_value = {
                "base_session_transcripts": [],
                "comparison_call_transcripts": [],
            }
            mock_recordings.return_value = {
                "baseline": {"stereo": "https://example.com/baseline.wav"},
                "simulated": {"stereo": "https://example.com/simulated.wav"},
            }

            response = SessionComparisonChatSimView.as_view()(
                request, call_execution_id=call_exec_id
            )

        assert response.status_code == status.HTTP_200_OK
        data = response.data
        assert data["status"] is True
        assert "comparison_metrics" in data["result"]
        assert "comparison_transcripts" in data["result"]
        assert "comparison_recordings" in data["result"]
        mock_span.assert_called_once()
        assert mock_span.call_args.args == ("trace-456",)
        # The baseline trace id comes from row metadata, so the span read is
        # pinned to the caller's organization's projects.
        assert "project_ids" in mock_span.call_args.kwargs
        span = mock_span.return_value
        mock_metrics.assert_called_once_with(fake_call_exec, "trace-456", _span=span)
        mock_transcripts.assert_called_once_with(
            fake_call_exec, "trace-456", _span=span
        )
        mock_recordings.assert_called_once_with(fake_call_exec, "trace-456", _span=span)

    def test_get_rejects_not_completed_execution(self, user):
        factory = APIRequestFactory()
        request = factory.get("/simulate/call-executions/x/session-comparison/")
        force_authenticate(request, user=user)

        call_exec_id = uuid.uuid4()
        fake_call_exec = SimpleNamespace(
            id=call_exec_id,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            status=CallExecution.CallStatus.ONGOING,
            row_id=uuid.uuid4(),
        )

        with patch(
            "simulate.views.session_comparison_chat_sim.get_object_or_404"
        ) as mock_get_obj:
            mock_get_obj.return_value = fake_call_exec
            response = SessionComparisonChatSimView.as_view()(
                request, call_execution_id=call_exec_id
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["status"] is False
        assert response.data["result"] == "Call execution is not completed yet"

    def test_get_rejects_missing_row_id(self, user):
        factory = APIRequestFactory()
        request = factory.get("/simulate/call-executions/x/session-comparison/")
        force_authenticate(request, user=user)

        call_exec_id = uuid.uuid4()
        fake_call_exec = SimpleNamespace(
            id=call_exec_id,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            status=CallExecution.CallStatus.COMPLETED,
            row_id=None,
        )

        with patch(
            "simulate.views.session_comparison_chat_sim.get_object_or_404"
        ) as mock_get_obj:
            mock_get_obj.return_value = fake_call_exec
            response = SessionComparisonChatSimView.as_view()(
                request, call_execution_id=call_exec_id
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["status"] is False
        assert response.data["result"] == "Row ID is not associated which is required"

    def test_get_rejects_missing_session_id_for_text(self, user):
        """Text calls without session_id in metadata return 400."""
        factory = APIRequestFactory()
        request = factory.get("/simulate/call-executions/x/session-comparison/")
        force_authenticate(request, user=user)

        call_exec_id = uuid.uuid4()
        fake_call_exec = SimpleNamespace(
            id=call_exec_id,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            status=CallExecution.CallStatus.COMPLETED,
            row_id=uuid.uuid4(),
        )
        fake_row = SimpleNamespace(metadata={})

        with patch(
            "simulate.views.session_comparison_chat_sim.get_object_or_404"
        ) as mock_get_obj:
            mock_get_obj.side_effect = [fake_call_exec, fake_row]
            response = SessionComparisonChatSimView.as_view()(
                request, call_execution_id=call_exec_id
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["status"] is False
        assert response.data["result"] == "No session ID found for comparison"

    def test_get_rejects_non_replay_voice_execution(self, user):
        """Voice calls without a replay baseline return 400."""
        factory = APIRequestFactory()
        request = factory.get("/simulate/call-executions/x/session-comparison/")
        force_authenticate(request, user=user)

        call_exec_id = uuid.uuid4()
        fake_call_exec = SimpleNamespace(
            id=call_exec_id,
            simulation_call_type=CallExecution.SimulationCallType.VOICE,
            status=CallExecution.CallStatus.COMPLETED,
            row_id=uuid.uuid4(),
            test_execution=None,
        )
        fake_row = SimpleNamespace(metadata={"intent_id": None})

        with patch(
            "simulate.views.session_comparison_chat_sim.get_object_or_404"
        ) as mock_get_obj:
            mock_get_obj.side_effect = [fake_call_exec, fake_row]
            response = SessionComparisonChatSimView.as_view()(
                request, call_execution_id=call_exec_id
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["status"] is False
        assert (
            response.data["result"]
            == "Comparison is only available for replay sessions"
        )

    def test_get_returns_500_on_unexpected_exception(self, user):
        factory = APIRequestFactory()
        request = factory.get("/simulate/call-executions/x/session-comparison/")
        force_authenticate(request, user=user)

        call_exec_id = uuid.uuid4()
        with patch(
            "simulate.views.session_comparison_chat_sim.get_object_or_404",
            side_effect=Exception("boom"),
        ):
            response = SessionComparisonChatSimView.as_view()(
                request, call_execution_id=call_exec_id
            )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert "Failed to compare session chat simulations" in response.data["result"]


@pytest.mark.integration
@pytest.mark.django_db
def test_out_of_scope_session_returns_404_not_500(
    auth_client,
    completed_text_call_execution,
    tracer_project,
    run_test,
    session_id,
):
    other_org = Organization.objects.create(name="Foreign Session Org")
    other_project = Project.objects.create(
        name="Foreign Session Project",
        organization=other_org,
        model_type=tracer_project.model_type,
        trace_type=tracer_project.trace_type,
    )
    Trace.objects.create(project=other_project, session_id=uuid.UUID(session_id))

    url = f"/simulate/call-executions/{completed_text_call_execution.pk}/session-comparison/"
    with patch("tracer.services.trajectdb.span_reader.get_reader") as get_reader:
        response = auth_client.get(url)

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json()["status"] is False
    get_reader.assert_not_called()


@pytest.mark.integration
@pytest.mark.django_db
def test_legacy_account_without_membership_row_fails_closed_with_404(
    completed_text_call_execution,
    trace_session,
    tracer_project,
    organization,
    workspace,
    user,
):
    membership = user.get_membership(organization)
    assert membership is not None
    membership.delete()
    session_id = str(trace_session.id)

    with patch("tracer.services.trajectdb.span_reader.get_reader") as get_reader:
        response = _compare_without_workspace(
            completed_text_call_execution,
            session_id,
            organization,
            user,
            expect_resolve=False,
        )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.data["status"] is False
    get_reader.assert_not_called()


@pytest.mark.integration
@pytest.mark.django_db
def test_transcripts_and_metrics_use_the_same_remap_survivor_session_id(
    auth_client,
    completed_text_call_execution,
    tracer_project,
    run_test,
    session_id,
    session_reader,
):
    from datetime import UTC, datetime

    survivor_id = str(uuid.uuid4())
    session_reader.remap_groups.return_value = {session_id: survivor_id}
    session_reader.aggregate_by_session_ids.return_value = {
        survivor_id: {
            "start_time": datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC),
            "end_time": datetime(2026, 1, 1, 12, 0, 10, tzinfo=UTC),
            "tokens": 120,
            "traces_count": 1,
        }
    }
    ReplaySession.objects.create(
        project=tracer_project,
        scenario=completed_text_call_execution.scenario,
        run_test=run_test,
        replay_type=ReplayType.SESSION,
        ids=[session_id],
    )
    Trace.objects.create(
        project=tracer_project,
        session_id=uuid.UUID(survivor_id),
        input="hello survivor",
        output="hi from survivor",
    )

    url = f"/simulate/call-executions/{completed_text_call_execution.pk}/session-comparison/"
    response = auth_client.get(url)

    assert response.status_code == status.HTTP_200_OK, response.content
    session_reader.aggregate_by_session_ids.assert_called_once_with(
        [survivor_id],
        project_id=str(tracer_project.pk),
    )
    base_transcripts = response.json()["result"]["comparison_transcripts"][
        "base_session_transcripts"
    ]
    assert [m["messages"] for m in base_transcripts] == [
        ["hello survivor"],
        ["hi from survivor"],
    ]


@pytest.mark.integration
@pytest.mark.django_db
def test_transcripts_cover_every_id_of_a_remapped_session(tracer_project):
    from simulate.utils.session_comparison import fetch_base_session_transcripts

    survivor_id, new_id, other_old_id, unrelated_id = (
        str(uuid.uuid4()) for _ in range(4)
    )
    group = dict.fromkeys((survivor_id, new_id, other_old_id), survivor_id)
    # Traces keep the session ID they were ingested with, before and after the
    # session got its new ID.
    for session_id, turn in (
        (survivor_id, "first"),
        (other_old_id, "second"),
        (unrelated_id, "another session"),
        (new_id, "third"),
    ):
        Trace.objects.create(
            project=tracer_project,
            session_id=uuid.UUID(session_id),
            input=turn,
            output=f"{turn} reply",
        )

    with patch("tracer.services.trajectdb.span_reader.get_reader") as get_reader:
        reader = get_reader.return_value.__enter__.return_value
        reader.remap_groups.return_value = group
        for asked in (survivor_id, new_id, other_old_id):
            transcripts = fetch_base_session_transcripts(
                asked, project_id=str(tracer_project.pk)
            )
            assert [m["messages"][0] for m in transcripts] == [
                "first",
                "first reply",
                "second",
                "second reply",
                "third",
                "third reply",
            ]
