"""Empty current_path guard: an unavailable branch analysis is never stored."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from model_hub.models.choices import StatusType
from simulate.models import (
    AgentDefinition,
    CallExecution,
    RunTest,
    Scenarios,
)
from simulate.models.test_execution import (
    TestExecution as SimulationTestExecution,
)
from simulate.services.branch_deviation_analyzer import (
    BranchAnalysis,
    BranchDeviationAnalyzer,
)

_EXECUTOR_ANALYZER = "simulate.services.test_executor.BranchDeviationAnalyzer"


@pytest.fixture
def inbound_call(db, organization, workspace):
    agent_definition = AgentDefinition.objects.create(
        agent_name=f"Voice Agent {workspace.id} empty-path",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        inbound=True,
        description="Agent for empty-path guard tests",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    scenario = Scenarios.objects.create(
        name=f"Scenario {workspace.id} empty-path",
        description="Scenario for empty-path guard tests",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent_definition,
        status=StatusType.COMPLETED.value,
    )
    run_test = RunTest.objects.create(
        name=f"Run {workspace.id} empty-path",
        description="Run for empty-path guard tests",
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
    return CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
        provider_call_data={"vapi": {"id": "vapi-inbound-empty-path"}},
        call_metadata={"call_direction": "inbound"},
        call_type="inboundPhoneCall",
        service_provider_call_id="vapi-inbound-empty-path",
    )


def _executor():
    from simulate.services.test_executor import TestExecutor

    # Skip __init__ so no real voice provider client is built.
    executor = TestExecutor.__new__(TestExecutor)
    executor.system_voice_provider = "vapi"
    executor.voice_service_manager = MagicMock()
    executor.voice_service_manager.get_call.return_value.transcript = {
        "vapi": {
            "transcripts": [
                {
                    "speaker_role": "user",
                    "content": "Hello there.",
                    "start_time_ms": 0,
                    "end_time_ms": 500,
                }
            ]
        }
    }
    return executor


def _analysis(current_path, expected_path=None):
    return BranchAnalysis(
        new_nodes=[],
        new_edges=[],
        current_path=current_path,
        expected_path=expected_path or [],
        analysis_summary="analysis" if current_path else "unavailable",
    )


def _run_fetch(call_execution, analysis):
    executor = _executor()
    with patch(_EXECUTOR_ANALYZER) as analyzer_cls:
        analyzer_cls.return_value.analyze_call_execution_branch.return_value = analysis
        analyzer_cls.return_value.input_fingerprint_for_call.return_value = (
            "fp-post-call"
        )
        executor._fetch_and_store_transcript(str(call_execution.id))
    analyzer_cls.return_value.analyze_call_execution_branch.assert_called_once()
    call_execution.refresh_from_db()


@pytest.mark.integration
class TestExecutorEmptyCurrentPath:
    def test_empty_current_path_is_not_stored(self, inbound_call):
        _run_fetch(inbound_call, _analysis([]))

        assert "branch_analysis" not in (inbound_call.analysis_data or {})

    def test_empty_current_path_keeps_existing_analysis_data(self, inbound_call):
        inbound_call.analysis_data = {"other": {"score": 1}}
        inbound_call.save(update_fields=["analysis_data"])

        _run_fetch(inbound_call, _analysis([]))

        assert inbound_call.analysis_data == {"other": {"score": 1}}

    def test_non_empty_current_path_is_stored(self, inbound_call):
        _run_fetch(inbound_call, _analysis(["start"], ["start", "end"]))

        stored = inbound_call.analysis_data["branch_analysis"]
        assert stored["current_path"] == ["start"]
        assert stored["expected_path"] == ["start", "end"]
        assert stored["input_fingerprint"] == "fp-post-call"


_BRANCHES = [{"path": ["start", "verify_identity", "resolve_issue"]}]
_TURNS = [
    {"speaker_role": "assistant", "content": "This is the support line."},
    {"speaker_role": "user", "content": "Can you check my account?"},
]


def _analyze(reply):
    analyzer = BranchDeviationAnalyzer()
    analyzer._sda = MagicMock()
    analyzer._sda.llm._get_completion_content.return_value = reply
    scenario_graph = SimpleNamespace(
        name="Support graph",
        scenario=SimpleNamespace(name="Support"),
        graph_config={},
    )
    return analyzer._analyze_with_llm(
        _TURNS,
        _BRANCHES,
        scenario_graph,
        SimpleNamespace(call_metadata={}),
    )


def _reply(current_path):
    return json.dumps(
        {
            "newNodes": [],
            "newEdges": [],
            "currentPath": current_path,
            "expectedPath": ["start", "verify_identity", "resolve_issue"],
            "analysis_summary": "Model summary.",
        }
    )


@pytest.mark.unit
class TestAnalyzerEmptyCurrentPath:
    @pytest.mark.parametrize("model_path", [[], ["collect_info", "faq"]])
    def test_no_graph_nodes_gives_unavailable_analysis(self, model_path):
        analysis = _analyze(_reply(model_path))

        assert analysis.current_path == []
        assert analysis.expected_path == []
        assert analysis.new_nodes == []
        assert analysis.new_edges == []
        assert "unavailable" in analysis.analysis_summary
