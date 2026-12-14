"""Rendering + speaker-role assertions for call transcripts, aggregated transcripts, and branch analysis."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from model_hub.models.choices import StatusType
from simulate.models import (
    AgentDefinition,
    CallExecution,
    CallTranscript,
    RunTest,
    Scenarios,
)
from simulate.models.scenario_graph import ScenarioGraph
from simulate.models.test_execution import (
    TestExecution as SimulationTestExecution,
)
from simulate.services.branch_deviation_analyzer import (
    BranchAnalysis,
    BranchDeviationAnalyzer,
)


def _create_voice_call_execution(
    organization,
    workspace,
    *,
    provider_call_data,
    call_metadata,
    call_type,
    name_suffix="",
):
    """Seed a full RunTest->TestExecution->CallExecution chain for VOICE.

    Provider metadata is parameterised so the same helper produces
    VAPI-inbound, VAPI-outbound and LiveKit rows without repeating the
    surrounding scaffolding.
    """
    agent_definition = AgentDefinition.objects.create(
        agent_name=f"Voice Agent {workspace.id}{name_suffix}",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        inbound=True,
        description="Agent for transcript-rendering tests",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    scenario = Scenarios.objects.create(
        name=f"Scenario {workspace.id}{name_suffix}",
        description="Scenario for transcript-rendering tests",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent_definition,
        status=StatusType.COMPLETED.value,
    )
    run_test = RunTest.objects.create(
        name=f"Run {workspace.id}{name_suffix}",
        description="Run for transcript-rendering tests",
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
    call_execution = CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
        provider_call_data=provider_call_data,
        call_metadata=call_metadata,
        call_type=call_type,
    )
    return call_execution


def _seed_transcripts(call_execution, rows):
    """Persist the transcript rows in the given order.

    Each row is (speaker_role, content, start_time_ms). Rows are stored
    in a scrambled order relative to start_time_ms so the endpoint's
    ordering guarantee gets exercised.
    """
    for speaker_role, content, start_time_ms in rows:
        CallTranscript.objects.create(
            call_execution=call_execution,
            speaker_role=speaker_role,
            content=content,
            start_time_ms=start_time_ms,
            end_time_ms=start_time_ms + 500,
        )


@pytest.fixture
def vapi_inbound_call(db, organization, workspace):
    return _create_voice_call_execution(
        organization,
        workspace,
        provider_call_data={"vapi": {"id": "vapi-inbound-1"}},
        call_metadata={"call_direction": "inbound"},
        call_type="inboundPhoneCall",
        name_suffix=" vapi-in",
    )


@pytest.fixture
def vapi_outbound_call(db, organization, workspace):
    return _create_voice_call_execution(
        organization,
        workspace,
        provider_call_data={"vapi": {"id": "vapi-outbound-1"}},
        call_metadata={"call_direction": "outbound"},
        call_type="outboundPhoneCall",
        name_suffix=" vapi-out",
    )


@pytest.fixture
def livekit_call(db, organization, workspace):
    return _create_voice_call_execution(
        organization,
        workspace,
        provider_call_data={"livekit": {"room": "room-1"}},
        call_metadata={"call_direction": "inbound"},
        call_type="inboundPhoneCall",
        name_suffix=" livekit",
    )


@pytest.mark.integration
@pytest.mark.api
class TestCallTranscriptRendering:
    """GET /simulate/call-executions/<id>/transcripts/ body assertions."""

    def test_vapi_inbound_transcripts_apply_speaker_role_swap(
        self, auth_client, vapi_inbound_call
    ):
        # DB rows use the raw Vapi shape: `assistant` holds the FAGI
        # simulator persona, `user` holds the tested agent. The read
        # boundary must swap them so the FE sees tested-agent content
        # under `assistant`.
        _seed_transcripts(
            vapi_inbound_call,
            [
                ("assistant", "Hello, this is the simulator persona.", 2000),
                ("user", "Hi, tested agent speaking.", 1000),
                ("assistant", "Follow-up simulator line.", 3000),
            ],
        )

        response = auth_client.get(
            f"/simulate/call-executions/{vapi_inbound_call.id}/transcripts/"
        )

        assert response.status_code == 200
        body = response.data
        assert body["call_execution_id"] == str(vapi_inbound_call.id)
        transcripts = body["transcripts"]
        assert body["total_transcripts"] == 3
        assert len(transcripts) == 3

        # Ordering is by start_time_ms ascending regardless of insert order.
        assert [t["start_time_ms"] for t in transcripts] == [1000, 2000, 3000]

        # VAPI inbound swap: DB `user` (tested agent) -> emitted `assistant`;
        # DB `assistant` (simulator) -> emitted `user`.
        assert transcripts[0]["speaker_role"] == "assistant"
        assert "tested agent" in transcripts[0]["content"]
        assert transcripts[1]["speaker_role"] == "user"
        assert "simulator persona" in transcripts[1]["content"]
        assert transcripts[2]["speaker_role"] == "user"
        assert "Follow-up simulator" in transcripts[2]["content"]

    def test_vapi_outbound_transcripts_pass_through_roles(
        self, auth_client, vapi_outbound_call
    ):
        # VAPI outbound: raw shape already matches the platform
        # convention (`assistant` = tested agent), so no swap should fire.
        _seed_transcripts(
            vapi_outbound_call,
            [
                ("assistant", "Tested agent greeting.", 1000),
                ("user", "Simulator reply.", 2000),
            ],
        )

        response = auth_client.get(
            f"/simulate/call-executions/{vapi_outbound_call.id}/transcripts/"
        )

        assert response.status_code == 200
        transcripts = response.data["transcripts"]
        assert transcripts[0]["speaker_role"] == "assistant"
        assert "Tested agent greeting" in transcripts[0]["content"]
        assert transcripts[1]["speaker_role"] == "user"
        assert "Simulator reply" in transcripts[1]["content"]

    def test_livekit_transcripts_pass_through_roles(self, auth_client, livekit_call):
        # LiveKit rows are normalised at the worker; the read boundary
        # must not re-swap them regardless of direction.
        _seed_transcripts(
            livekit_call,
            [
                ("assistant", "Tested agent line.", 1000),
                ("user", "Simulator line.", 2000),
            ],
        )

        response = auth_client.get(
            f"/simulate/call-executions/{livekit_call.id}/transcripts/"
        )

        assert response.status_code == 200
        transcripts = response.data["transcripts"]
        assert transcripts[0]["speaker_role"] == "assistant"
        assert "Tested agent line" in transcripts[0]["content"]
        assert transcripts[1]["speaker_role"] == "user"
        assert "Simulator line" in transcripts[1]["content"]

    def test_empty_transcripts_returns_empty_list(self, auth_client, vapi_inbound_call):
        response = auth_client.get(
            f"/simulate/call-executions/{vapi_inbound_call.id}/transcripts/"
        )

        assert response.status_code == 200
        assert response.data["transcripts"] == []
        assert response.data["total_transcripts"] == 0
        assert response.data["call_execution_id"] == str(vapi_inbound_call.id)


@pytest.mark.integration
@pytest.mark.api
class TestTestExecutionTranscriptRendering:
    """GET /simulate/test-executions/<id>/transcripts/ body assertions."""

    def test_test_execution_aggregates_transcripts_with_swap(
        self, auth_client, vapi_inbound_call
    ):
        _seed_transcripts(
            vapi_inbound_call,
            [
                ("assistant", "Simulator opening.", 1000),
                ("user", "Tested agent opening.", 500),
            ],
        )

        response = auth_client.get(
            f"/simulate/test-executions/{vapi_inbound_call.test_execution_id}"
            "/transcripts/"
        )

        assert response.status_code == 200
        body = response.data
        # The view forwards the URL-captured UUID directly (unlike the
        # per-call transcript view, which stringifies its id). Compare as
        # UUID so the assertion survives that shape.
        assert str(body["test_execution_id"]) == str(
            vapi_inbound_call.test_execution_id
        )
        assert body["total_calls"] == 1
        assert body["total_transcripts"] == 2
        calls = body["calls"]
        assert len(calls) == 1
        call = calls[0]
        assert call["call_execution_id"] == str(vapi_inbound_call.id)
        assert call["scenario_name"] == vapi_inbound_call.scenario.name

        transcripts = call["transcripts"]
        # Order by start_time_ms ascending across the aggregated bundle.
        assert [t["start_time_ms"] for t in transcripts] == [500, 1000]
        # VAPI inbound swap fires at the aggregated view too.
        assert transcripts[0]["speaker_role"] == "assistant"
        assert "Tested agent opening" in transcripts[0]["content"]
        assert transcripts[1]["speaker_role"] == "user"
        assert "Simulator opening" in transcripts[1]["content"]

    def test_test_execution_livekit_transcripts_pass_through(
        self, auth_client, livekit_call
    ):
        _seed_transcripts(
            livekit_call,
            [
                ("assistant", "Tested agent LK.", 1000),
                ("user", "Simulator LK.", 2000),
            ],
        )

        response = auth_client.get(
            f"/simulate/test-executions/{livekit_call.test_execution_id}/transcripts/"
        )

        assert response.status_code == 200
        transcripts = response.data["calls"][0]["transcripts"]
        assert transcripts[0]["speaker_role"] == "assistant"
        assert "Tested agent LK" in transcripts[0]["content"]
        assert transcripts[1]["speaker_role"] == "user"

    def test_test_execution_empty_transcripts_returns_empty_list(
        self, auth_client, vapi_inbound_call
    ):
        response = auth_client.get(
            f"/simulate/test-executions/{vapi_inbound_call.test_execution_id}"
            "/transcripts/"
        )

        assert response.status_code == 200
        body = response.data
        assert body["total_calls"] == 1
        assert body["total_transcripts"] == 0
        assert body["calls"][0]["transcripts"] == []


@pytest.mark.integration
@pytest.mark.api
class TestCallBranchAnalysisRendering:
    """GET+POST /simulate/call-executions/<id>/branch-analysis/ body shape."""

    def test_branch_analysis_get_returns_analysis_shape(
        self, auth_client, vapi_inbound_call
    ):
        # Prime analysis_data so the view returns the cached branch
        # analysis instead of invoking the LLM-backed analyzer.
        vapi_inbound_call.analysis_data = {
            "branch_analysis": {
                "new_nodes": [{"id": "n1", "label": "Greet"}],
                "new_edges": [{"source": "start", "target": "n1"}],
                "current_path": ["start", "n1"],
                "expected_path": ["start", "n1", "n2"],
                "analysis_summary": "Agent deviated at step 2.",
            }
        }
        vapi_inbound_call.save(update_fields=["analysis_data"])

        response = auth_client.get(
            f"/simulate/call-executions/{vapi_inbound_call.id}/branch-analysis/"
        )

        assert response.status_code == 200
        body = response.data
        assert body["call_execution_id"] == str(vapi_inbound_call.id)
        assert body["scenario_id"] == str(vapi_inbound_call.scenario.id)
        assert body["scenario_name"] == vapi_inbound_call.scenario.name
        analysis = body["analysis"]
        for key in (
            "new_nodes",
            "new_edges",
            "current_path",
            "expected_path",
            "analysis_summary",
        ):
            assert key in analysis
        assert analysis["current_path"] == ["start", "n1"]
        assert analysis["expected_path"] == ["start", "n1", "n2"]
        assert analysis["analysis_summary"] == "Agent deviated at step 2."

    def test_branch_analysis_post_returns_deviation_payload(
        self, auth_client, organization, vapi_inbound_call
    ):
        # POST requires a live ScenarioGraph; the analyzer + graph
        # scenario lookup are mocked so we exercise the response
        # assembly deterministically without touching the LLM path.
        scenario_graph = ScenarioGraph.objects.create(
            scenario=vapi_inbound_call.scenario,
            organization=organization,
            name="Test Scenario Graph",
        )

        fake_analysis = BranchAnalysis(
            new_nodes=[{"id": "d1", "label": "Deviation"}],
            new_edges=[{"source": "n1", "target": "d1"}],
            current_path=["start", "n1", "d1"],
            expected_path=["start", "n1", "n2"],
            analysis_summary="One deviation detected.",
        )
        fake_deviation = {
            "nodes": fake_analysis.new_nodes,
            "edges": fake_analysis.new_edges,
            "current_path": fake_analysis.current_path,
            "expected_path": fake_analysis.expected_path,
            "analysis_summary": fake_analysis.analysis_summary,
            "deviation_count": 1,
        }

        with (
            patch(
                "simulate.views.call_transcript.BranchDeviationAnalyzer"
                ".analyze_call_execution_branch",
                return_value=fake_analysis,
            ),
            patch(
                "simulate.views.call_transcript.BranchDeviationAnalyzer"
                "._get_scenario_graph",
                return_value=scenario_graph,
            ),
            patch(
                "simulate.views.call_transcript.BranchDeviationAnalyzer"
                ".create_deviation_nodes_and_edges",
                return_value=fake_deviation,
            ),
        ):
            response = auth_client.post(
                f"/simulate/call-executions/{vapi_inbound_call.id}/branch-analysis/",
                {},
                format="json",
            )

        assert response.status_code == 200
        body = response.data
        assert body["call_execution_id"] == str(vapi_inbound_call.id)
        assert body["scenario_graph_id"] == str(scenario_graph.id)
        assert body["deviation_data"] == fake_deviation
        assert "1 deviation" in body["message"]

    def test_branch_analysis_get_does_not_store_unavailable_analysis(
        self, auth_client, vapi_inbound_call
    ):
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
        ):
            response = auth_client.get(
                f"/simulate/call-executions/{vapi_inbound_call.id}/branch-analysis/"
            )

        assert response.status_code == 200
        assert response.data["analysis"]["current_path"] == []
        vapi_inbound_call.refresh_from_db()
        assert "branch_analysis" not in (vapi_inbound_call.analysis_data or {})

    def test_branch_analysis_get_is_read_only_without_stored_analysis(
        self, auth_client, vapi_inbound_call
    ):
        vapi_inbound_call.analysis_data = None
        vapi_inbound_call.save(update_fields=["analysis_data"])

        with patch(
            "simulate.views.call_transcript.BranchDeviationAnalyzer"
        ) as analyzer_cls:
            response = auth_client.get(
                f"/simulate/call-executions/{vapi_inbound_call.id}/branch-analysis/"
            )

        assert response.status_code == 200
        assert response.data["analysis"] == {
            "new_nodes": [],
            "new_edges": [],
            "current_path": [],
            "expected_path": [],
            "analysis_summary": "",
        }
        analyzer_cls.assert_not_called()
        vapi_inbound_call.refresh_from_db()
        assert vapi_inbound_call.analysis_data is None


_GRAPH_BRANCHES = [
    {"path": ["start", "verify_identity", "resolve_issue"]},
    {"path": ["start", "verify_identity", "transfer_agent"]},
]

# Each turn trips the keyword stage guess: "hi" inside "this", "can you",
# "problem" and "schedule" give start, collect_info, identify_problem and
# close_conversation, a longer list than the model's path.
_KEYWORD_TURNS = [
    {"speaker_role": "assistant", "content": "This is the support line."},
    {"speaker_role": "user", "content": "Can you check my account?"},
    {"speaker_role": "user", "content": "I have a problem with my bill."},
    {"speaker_role": "assistant", "content": "Let me schedule it for you."},
]


def _analyze(reply, graph_config=None):
    analyzer = BranchDeviationAnalyzer()
    analyzer._sda = MagicMock()
    analyzer._sda.llm._get_completion_content.return_value = reply
    scenario_graph = SimpleNamespace(
        name="Support graph",
        scenario=SimpleNamespace(name="Support"),
        graph_config=graph_config or {},
    )
    return analyzer._analyze_with_llm(
        _KEYWORD_TURNS,
        _GRAPH_BRANCHES,
        scenario_graph,
        SimpleNamespace(call_metadata={}),
    )


def _model_reply(current_path):
    return json.dumps(
        {
            "newNodes": [],
            "newEdges": [],
            "currentPath": current_path,
            "expectedPath": ["start", "verify_identity", "resolve_issue"],
            "analysis_summary": "Agent verified the caller.",
        }
    )


@pytest.mark.unit
class TestBranchAnalysisCurrentPath:
    """current_path only ever holds scenario graph node names."""

    def test_model_path_is_not_replaced_by_keyword_stages(self):
        analysis = _analyze(_model_reply(["start", "verify_identity"]))

        assert analysis.current_path == ["start", "verify_identity"]

    def test_non_graph_names_are_dropped_from_model_path(self):
        analysis = _analyze(
            _model_reply(["start", "collect_info", "verify_identity", "faq"]),
            graph_config={"graph_data": {"nodes": [{"name": "faq"}]}},
        )

        assert analysis.current_path == ["start", "verify_identity", "faq"]

    def test_unparseable_reply_marks_analysis_unavailable(self):
        analysis = _analyze("not json at all")

        assert analysis.current_path == []
        assert analysis.expected_path == []
        assert "unavailable" in analysis.analysis_summary


@pytest.mark.unit
class TestBranchAnalysisExpectedPath:
    """Which expected path the analyzer keeps, with the model call stubbed."""

    def test_most_aligned_branch_is_the_best_score_not_the_last(self):
        # Scores 0.8 and about 0.21: the first branch is the better match.
        branches = [
            {"path": ["start", "collect_info", "close"]},
            {"path": ["start", "a", "b", "c", "d"]},
        ]

        best = BranchDeviationAnalyzer()._find_most_aligned_expected_path(
            ["start", "collect_info"], branches
        )

        assert best == ["start", "collect_info", "close"]

    @staticmethod
    def _analyze(model_expected_path):
        analyzer = BranchDeviationAnalyzer()
        analyzer._sda = MagicMock()
        analyzer._sda.llm._get_completion_content.return_value = json.dumps(
            {
                "newNodes": [],
                "newEdges": [],
                "currentPath": ["start", "collect_info"],
                "expectedPath": model_expected_path,
                "analysis_summary": "Model analysis.",
            }
        )
        branches = [{"path": ["start", "collect_info", "close"]}]
        transcripts = [{"speaker_role": "agent", "content": "Hello there."}]

        with (
            patch.object(
                analyzer,
                "_extract_current_path_from_transcript",
                return_value=["start", "collect_info"],
            ),
            patch.object(analyzer, "_extract_psa_data", return_value=({}, {}, {})),
            patch.object(analyzer, "_create_analysis_prompt", return_value="prompt"),
        ):
            return analyzer._analyze_with_llm(
                transcripts, branches, MagicMock(), MagicMock()
            )

    def test_model_expected_path_is_not_replaced_by_a_longer_heuristic(self):
        analysis = self._analyze(["start", "collect_info"])

        assert analysis.analysis_summary == "Model analysis."
        assert analysis.expected_path == ["start", "collect_info"]

    def test_heuristic_expected_path_fills_an_empty_model_answer(self):
        analysis = self._analyze([])

        assert analysis.analysis_summary == "Model analysis."
        assert analysis.expected_path == ["start", "collect_info", "close"]
