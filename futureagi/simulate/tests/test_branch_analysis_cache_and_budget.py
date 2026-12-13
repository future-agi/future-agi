"""Tests for branch-analysis input caching, GET failure backoff, AI-credit gating, and org_id forwarding."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache

from accounts.tests.test_rbac_regressions import _viewer_client
from ee.usage.schemas.event_types import BillingEventType
from ee.usage.schemas.events import CheckResult
from model_hub.models.choices import StatusType
from simulate.models import (
    AgentDefinition,
    CallExecution,
    CallTranscript,
    RunTest,
    ScenarioGraph,
    Scenarios,
)
from simulate.models.test_execution import (
    TestExecution as SimulationTestExecution,
)
from simulate.services.branch_deviation_analyzer import (
    BranchAnalysis,
    BranchDeviationAnalyzer,
)


@pytest.fixture
def branch_analysis_call(db, organization, workspace):
    cache.clear()
    agent_definition = AgentDefinition.objects.create(
        agent_name=f"Voice Agent {workspace.id} branch-cache",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        inbound=True,
        description="Agent for branch analysis cache and budget tests",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    scenario = Scenarios.objects.create(
        name=f"Scenario {workspace.id} branch-cache",
        description="Scenario for branch analysis cache and budget tests",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent_definition,
        status=StatusType.COMPLETED.value,
    )
    ScenarioGraph.objects.create(
        name=f"Graph {workspace.id}",
        scenario=scenario,
        organization=organization,
        is_active=True,
        graph_config={
            "graph_data": {
                "nodes": [
                    {"name": "start", "type": "conversation", "isStart": True},
                    {"name": "verify", "type": "conversation"},
                    {"name": "resolve", "type": "conversation"},
                ],
                "edges": [
                    {"from": "start", "to": "verify"},
                    {"from": "verify", "to": "resolve"},
                ],
            }
        },
    )
    run_test = RunTest.objects.create(
        name=f"Run {workspace.id} branch-cache",
        description="Run for branch analysis cache and budget tests",
        agent_definition=agent_definition,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    test_execution = SimulationTestExecution.objects.create(
        run_test=run_test,
        status=SimulationTestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=1,
        agent_definition=agent_definition,
    )
    call = CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
        provider_call_data={"vapi": {"id": "vapi-branch-cache"}},
        call_metadata={"call_direction": "inbound"},
        call_type="inboundPhoneCall",
        service_provider_call_id="vapi-branch-cache",
    )
    CallTranscript.objects.create(
        call_execution=call,
        speaker_role=CallTranscript.SpeakerRole.ASSISTANT,
        content="Hello, how can I help you today?",
        start_time_ms=0,
        end_time_ms=500,
    )
    CallTranscript.objects.create(
        call_execution=call,
        speaker_role=CallTranscript.SpeakerRole.USER,
        content="Please check my account status.",
        start_time_ms=600,
        end_time_ms=1200,
    )
    return call


def _fake_llm_reply() -> str:
    return json.dumps(
        {
            "currentPath": ["start", "verify"],
            "expectedPath": ["start", "verify", "resolve"],
            "newNodes": [],
            "newEdges": [],
            "analysis_summary": "Followed start -> verify.",
        }
    )


@pytest.mark.integration
class TestCallBranchAnalysisCacheAndBudget:
    def test_workspace_viewer_receives_403_on_post(
        self, organization, workspace, branch_analysis_call
    ):
        viewer = _viewer_client(organization, workspace)

        with patch(
            "agentic_eval.core.llm.llm.LLM._get_completion_content",
            return_value=_fake_llm_reply(),
        ) as mock_llm:
            response = viewer.post(
                f"/simulate/call-executions/{branch_analysis_call.id}/branch-analysis/",
                {},
                format="json",
            )

        assert response.status_code == 403
        mock_llm.assert_not_called()

    def test_paused_budget_refuses_uncached_and_serves_cached(
        self, auth_client, organization, branch_analysis_call
    ):
        paused = CheckResult(
            allowed=False,
            error_code="BUDGET_PAUSED",
            reason="Usage paused — you set a budget limit for ai_credits",
            dimension="ai_credits",
        )
        url = f"/simulate/call-executions/{branch_analysis_call.id}/branch-analysis/"

        with (
            patch(
                "simulate.services.branch_deviation_analyzer.BranchDeviationAnalyzer._get_graph_branches",
                return_value=[{"path": ["start", "verify", "resolve"]}],
            ),
            patch(
                "ee.usage.services.metering.check_usage",
                return_value=paused,
            ),
            patch(
                "agentic_eval.core.llm.llm.LLM._get_completion_content",
                return_value=_fake_llm_reply(),
            ) as mock_llm,
        ):
            get_resp = auth_client.get(url)
            post_resp = auth_client.post(url, {}, format="json")

        assert get_resp.status_code == 402
        assert post_resp.status_code == 402
        mock_llm.assert_not_called()

        # Once a cached result exists, paused budget still serves cached results without LLM calls.
        branch_analysis_call.analysis_data = {
            "branch_analysis": {
                "new_nodes": [],
                "new_edges": [],
                "current_path": ["start", "verify"],
                "expected_path": ["start", "verify", "resolve"],
                "analysis_summary": "Cached branch analysis.",
            }
        }
        branch_analysis_call.save(update_fields=["analysis_data"])

        with (
            patch(
                "ee.usage.services.metering.check_usage",
                return_value=paused,
            ),
            patch(
                "agentic_eval.core.llm.llm.LLM._get_completion_content",
                return_value=_fake_llm_reply(),
            ) as mock_llm_cached,
        ):
            cached_get = auth_client.get(url)
            cached_post = auth_client.post(url, {}, format="json")

        assert cached_get.status_code == 200
        assert cached_get.data["analysis"]["current_path"] == ["start", "verify"]
        assert cached_post.status_code == 200
        mock_llm_cached.assert_not_called()

    def test_two_posts_reuse_cached_analysis_and_forward_org_id_to_llm(
        self, auth_client, organization, branch_analysis_call
    ):
        url = f"/simulate/call-executions/{branch_analysis_call.id}/branch-analysis/"
        captured_org_ids: list[str | None] = []
        mock_completion = MagicMock(return_value=_fake_llm_reply())

        class _FakeSDA:
            def __init__(self, org_id=None, **kwargs):
                captured_org_ids.append(org_id)
                self.llm = MagicMock()
                self.llm.org_id = org_id
                self.llm._get_completion_content = mock_completion

        with (
            patch(
                "simulate.services.branch_deviation_analyzer.BranchDeviationAnalyzer._get_graph_branches",
                return_value=[{"path": ["start", "verify", "resolve"]}],
            ),
            patch(
                "simulate.services.branch_deviation_analyzer.SyntheticDataAgent",
                _FakeSDA,
            ),
            patch(
                "ee.usage.services.metering.check_usage",
                return_value=CheckResult(allowed=True, dimension="ai_credits"),
            ) as mock_check,
            patch("ee.usage.services.emitter.emit") as mock_emit,
        ):
            first = auth_client.post(url, {}, format="json")
            second = auth_client.post(url, {}, format="json")

        assert first.status_code == 200
        assert second.status_code == 200
        assert mock_completion.call_count == 1
        assert captured_org_ids == [str(organization.id)]
        mock_check.assert_called_once_with(
            str(organization.id), BillingEventType.SYNTHETIC_DATA_GENERATION.value
        )
        mock_emit.assert_called_once()
        emitted_event = mock_emit.call_args.args[0]
        assert emitted_event.org_id == str(organization.id)
        assert emitted_event.event_type == BillingEventType.SYNTHETIC_DATA_GENERATION

    def test_get_backs_off_after_unavailable_analysis_without_recomputing(
        self, auth_client, branch_analysis_call
    ):
        url = f"/simulate/call-executions/{branch_analysis_call.id}/branch-analysis/"
        unavailable = BranchAnalysis(
            new_nodes=[],
            new_edges=[],
            current_path=[],
            expected_path=[],
            analysis_summary="Path analysis unavailable.",
        )

        with patch(
            "simulate.views.call_transcript.BranchDeviationAnalyzer"
            ".analyze_call_execution_branch",
            return_value=unavailable,
        ) as mock_analyze:
            first = auth_client.get(url)
            second = auth_client.get(url)

        assert first.status_code == 200
        assert second.status_code == 200
        assert mock_analyze.call_count == 1
        branch_analysis_call.refresh_from_db()
        assert "branch_analysis" not in (branch_analysis_call.analysis_data or {})


def test_branch_deviation_analyzer_passes_org_id_to_synthetic_data_agent():
    with patch(
        "simulate.services.branch_deviation_analyzer.SyntheticDataAgent"
    ) as mock_sda:
        analyzer = BranchDeviationAnalyzer(org_id="org-test-123")
        _ = analyzer.sda

    mock_sda.assert_called_once_with(org_id="org-test-123")
