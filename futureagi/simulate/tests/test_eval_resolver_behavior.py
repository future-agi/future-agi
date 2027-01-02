"""End-to-end behavior tests for the eval-mapping resolver on the rerun /
add-eval / update-mapping / chat-finalize path.

Constructs a real Django model chain against Postgres (via bin/test
docker-compose.test.yml), invokes
`TestExecutor._run_single_simulate_evaluation` directly, and mocks
`run_eval_func` at its import boundary so no LLM call is issued.
Assertions read the `mappings` payload handed to the mock (proving the
resolver produced the correct values) and the persisted
`SimulateEvalConfig.status` (proving the model save happens).
"""

import copy
import inspect
import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from model_hub.models.choices import DatasetSourceChoices, SourceChoices, StatusType
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate
from simulate.models import AgentDefinition, Scenarios
from simulate.models.agent_version import AgentVersion
from simulate.models.eval_config import SimulateEvalConfig
from simulate.models.run_test import RunTest
from simulate.models.simulator_agent import SimulatorAgent
from simulate.models.test_execution import CallExecution, TestExecution
from simulate.services.test_executor import (
    TestExecutor,
    _run_simulate_evaluations_task,
)
from simulate.utils.eval_summary import derive_kpi_output_type
from simulate.utils.verdicts import has_stored_verdict


@pytest.fixture
def agent_definition(db, organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="Test Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+15551230000",
        inbound=True,
        description="Test agent for resolver behavior",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.fixture
def agent_version(db, agent_definition, organization, workspace):
    return AgentVersion.objects.create(
        agent_definition=agent_definition,
        organization=organization,
        workspace=workspace,
        version_number=1,
        version_name="v1",
        configuration_snapshot={
            "description": "You are a helpful agent.",
            "assistant_id": "test-assistant-id",
        },
    )


@pytest.fixture
def simulator_agent(db, organization, workspace):
    return SimulatorAgent.objects.create(
        name="Test Simulator",
        prompt="You are a test simulator agent.",
        voice_provider="elevenlabs",
        voice_name="marissa",
        model="gpt-4",
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def dataset_for_scenario(db, organization, user, workspace):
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
    Cell.objects.create(dataset=dataset, column=col, row=row, value="row value")
    return dataset


@pytest.fixture
def scenario(db, organization, workspace, dataset_for_scenario, agent_definition):
    return Scenarios.objects.create(
        name="Test Scenario",
        description="Test scenario",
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
    rt = RunTest.objects.create(
        name="Test Run",
        description="Test run",
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=workspace,
    )
    rt.scenarios.add(scenario)
    return rt


@pytest.fixture
def test_execution(
    db, run_test, simulator_agent, agent_definition, agent_version, scenario
):
    return TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=1,
        simulator_agent=simulator_agent,
        agent_definition=agent_definition,
        agent_version=agent_version,
        scenario_ids=[str(scenario.id)],
    )


@pytest.fixture
def call_execution(db, test_execution, scenario, agent_version):
    return CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        phone_number="+15551230000",
        status=CallExecution.CallStatus.COMPLETED,
        agent_version=agent_version,
        recording_url="s3://bucket/rec.mp3",
        stereo_recording_url="s3://bucket/stereo.mp3",
        call_summary="Customer called about order 123.",
        ended_reason="customer-ended-call",
        duration_seconds=120,
        overall_score=8,
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
        response_time_ms=1500,
        avg_agent_latency_ms=8652,
        avg_stop_time_after_interruption_ms=400,
        user_interruption_count=2,
        user_interruption_rate=0.1,
        user_wpm=120.5,
        bot_wpm=150.2,
        talk_ratio=0.45,
        ai_interruption_count=1,
        ai_interruption_rate=0.05,
        cost_cents=250,
        customer_cost_cents=180,
        conversation_metrics_data={
            "avg_latency_ms": 900.5,
            "total_tokens": 3200,
            "input_tokens": 1800,
            "output_tokens": 1400,
            "turn_count": 12,
            "agent_talk_percentage": 55.5,
            "csat_score": 4.5,
        },
        provider_call_data={"vapi": {"call_id": "vapi-12345"}},
        customer_cost_breakdown={
            "llm": {"cost": 0.039254, "promptTokens": 18667, "completionTokens": 240},
            "stt": {"cost": 0.01405, "minutes": 1.83},
            "tts": {"cost": 0.010813, "characters": 983},
            "vapi": {"cost": 0.0},
        },
        customer_latency_metrics={
            "systemMetrics": {"overall_latency": 850, "p95_latency": 1200},
            "turnLatencies": [120, 340, 780],
        },
        tool_outputs=[
            {"name": "search", "duration_ms": 210, "result": {"status": "ok"}},
            {"name": "fetch", "duration_ms": 88, "result": {"status": "ok"}},
        ],
    )


@pytest.fixture
def chat_call_execution(db, test_execution, scenario, agent_version):
    """Chat-sim shape: voice-only metrics stay null; conversation_metrics_data
    populated."""
    return CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
        agent_version=agent_version,
        call_summary="Chat completed successfully.",
        ended_reason="chat-finished",
        duration_seconds=45,
        overall_score=9,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        conversation_metrics_data={
            "avg_latency_ms": 320.0,
            "total_tokens": 1800,
            "input_tokens": 1100,
            "output_tokens": 700,
            "turn_count": 8,
            "agent_talk_percentage": 50.0,
            "csat_score": 4.0,
        },
    )


@pytest.fixture
def eval_template(db, organization):
    return EvalTemplate.objects.create(
        name="Score Eval",
        config={"prompt": "Score the interaction"},
        organization=organization,
    )


@pytest.fixture
def transcript_data():
    return {
        "transcript": "Hello. Yes, order 123 shipped.",
        "voice_recording": "s3://bucket/rec.mp3",
        "assistant_recording": "s3://bucket/asst.mp3",
        "customer_recording": "s3://bucket/cust.mp3",
        "stereo_recording": "s3://bucket/stereo.mp3",
        "user_chat_transcript": "",
        "assistant_chat_transcript": "",
    }


def _make_eval(mapping, run_test, eval_template, config=None):
    return SimulateEvalConfig.objects.create(
        name=f"Eval {uuid.uuid4().hex[:6]}",
        eval_template=eval_template,
        run_test=run_test,
        mapping=mapping,
        config=config or {},
    )


def _run(eval_config, call_execution, transcript_data):
    return TestExecutor()._run_single_simulate_evaluation(
        eval_config, call_execution, transcript_data
    )


def _run_xl(eval_config, call_execution, transcript_data):
    """Exercise xl.py's `_run_single_evaluation` (temporal-activity path)."""
    from simulate.temporal.activities.xl import _run_single_evaluation

    return _run_single_evaluation(eval_config, call_execution, transcript_data)


_SUCCESS_STUB = {"output": "8", "reason": "ok", "output_type": "score"}


@pytest.mark.django_db
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
class TestDotFormMappingResolution:
    """Every FE-emitted dot-form value resolves to the same runtime value on both eval-runner paths."""

    @patch("simulate.services.test_executor.run_eval_func")
    def test_call_transcript_resolves_to_transcript_data_value(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval({"conversation": "call.transcript"}, run_test, eval_template)

        _run(ec, call_execution, transcript_data)

        mappings = mock_run.call_args.kwargs["mappings"]
        assert mappings["conversation"] == "Hello. Yes, order 123 shipped."

    @patch("simulate.services.test_executor.run_eval_func")
    def test_call_recording_url_resolves_to_call_execution_field(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval({"answer": "call.recording_url"}, run_test, eval_template)

        _run(ec, call_execution, transcript_data)

        mappings = mock_run.call_args.kwargs["mappings"]
        assert mappings["answer"] == "s3://bucket/rec.mp3"

    @patch("simulate.services.test_executor.run_eval_func")
    def test_call_summary_resolves_to_call_summary_field(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval({"summary": "call.summary"}, run_test, eval_template)

        _run(ec, call_execution, transcript_data)

        mappings = mock_run.call_args.kwargs["mappings"]
        assert mappings["summary"] == "Customer called about order 123."

    @patch("simulate.services.test_executor.run_eval_func")
    def test_call_agent_prompt_resolves_from_snapshot_description(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval({"system_prompt": "call.agent_prompt"}, run_test, eval_template)

        _run(ec, call_execution, transcript_data)

        mappings = mock_run.call_args.kwargs["mappings"]
        assert mappings["system_prompt"] == "You are a helpful agent."

    @patch("simulate.services.test_executor.run_eval_func")
    def test_call_status_resolves_via_context_map(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval({"s": "call.status"}, run_test, eval_template)

        _run(ec, call_execution, transcript_data)

        mappings = mock_run.call_args.kwargs["mappings"]
        assert mappings["s"] == CallExecution.CallStatus.COMPLETED.value

    @patch("simulate.services.test_executor.run_eval_func")
    def test_agent_dot_keys_resolve_via_context_map(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval(
            {"name": "agent.name", "desc": "agent.description"},
            run_test,
            eval_template,
        )

        _run(ec, call_execution, transcript_data)

        mappings = mock_run.call_args.kwargs["mappings"]
        assert mappings["name"] == "Test Agent"
        assert mappings["desc"] == "You are a helpful agent."


@pytest.mark.django_db
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
class TestLegacyUnderscoreCompatibility:
    """Legacy underscore-form mapping values keep resolving (pre-dot-form configs must not regress)."""

    @patch("simulate.services.test_executor.run_eval_func")
    def test_underscore_transcript_still_resolves(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval({"input": "transcript"}, run_test, eval_template)

        _run(ec, call_execution, transcript_data)

        mappings = mock_run.call_args.kwargs["mappings"]
        assert mappings["input"] == "Hello. Yes, order 123 shipped."

    @patch("simulate.services.test_executor.run_eval_func")
    def test_underscore_agent_prompt_still_resolves_from_snapshot(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval({"sp": "agent_prompt"}, run_test, eval_template)

        _run(ec, call_execution, transcript_data)

        mappings = mock_run.call_args.kwargs["mappings"]
        assert mappings["sp"] == "You are a helpful agent."


@pytest.mark.django_db
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
class TestEvalConfigStatusPersistence:
    """`SimulateEvalConfig.status` is persisted on both success and failure paths."""

    @patch("simulate.services.test_executor.run_eval_func")
    def test_status_completed_after_successful_run(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval({"x": "call.transcript"}, run_test, eval_template)

        _run(ec, call_execution, transcript_data)

        ec.refresh_from_db()
        assert ec.status == StatusType.COMPLETED.value

    @patch("simulate.services.test_executor.run_eval_func")
    def test_status_failed_after_exception(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        mock_run.side_effect = RuntimeError("boom")
        ec = _make_eval({"x": "call.transcript"}, run_test, eval_template)

        with pytest.raises(RuntimeError):
            _run(ec, call_execution, transcript_data)

        ec.refresh_from_db()
        assert ec.status == StatusType.FAILED.value

    @staticmethod
    def _removed_mid_grade(ec):
        """Remove and rename the eval while its grader is running, as the
        drawer's remove button and a rename can."""
        SimulateEvalConfig.objects.filter(id=ec.id).update(
            deleted=True, name="Renamed mid-grade"
        )

    @patch("simulate.services.test_executor.run_eval_func")
    def test_a_finished_grade_keeps_a_removal_made_while_it_ran(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        ec = _make_eval({"x": "call.transcript"}, run_test, eval_template)

        def grade_while_removed(*args, **kwargs):
            self._removed_mid_grade(ec)
            return _SUCCESS_STUB

        mock_run.side_effect = grade_while_removed

        _run(ec, call_execution, transcript_data)

        stored = SimulateEvalConfig.all_objects.get(id=ec.id)
        assert stored.deleted is True
        assert stored.name == "Renamed mid-grade"
        assert stored.status == StatusType.COMPLETED.value

    @patch("simulate.services.test_executor.run_eval_func")
    def test_a_failed_grade_keeps_a_removal_made_while_it_ran(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        ec = _make_eval({"x": "call.transcript"}, run_test, eval_template)

        def fail_while_removed(*args, **kwargs):
            self._removed_mid_grade(ec)
            raise RuntimeError("boom")

        mock_run.side_effect = fail_while_removed

        with pytest.raises(RuntimeError):
            _run(ec, call_execution, transcript_data)

        stored = SimulateEvalConfig.all_objects.get(id=ec.id)
        assert stored.deleted is True
        assert stored.name == "Renamed mid-grade"
        assert stored.status == StatusType.FAILED.value


@pytest.mark.django_db
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
class TestCallContextPropagation:
    """`call_context` reaches `run_eval_func` only when the eval opts in via `config.data_injection.call_context`."""

    @patch("simulate.services.test_executor.run_eval_func")
    def test_call_context_is_none_when_data_injection_disabled(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval({"x": "call.transcript"}, run_test, eval_template)

        _run(ec, call_execution, transcript_data)

        assert mock_run.call_args.kwargs["call_context"] is None

    @patch("simulate.services.test_executor.run_eval_func")
    def test_call_context_populated_when_data_injection_enabled(
        self,
        mock_run,
        run_test,
        call_execution,
        transcript_data,
        eval_template,
    ):
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval(
            {"x": "call.transcript"},
            run_test,
            eval_template,
            config={"data_injection": {"call_context": True}},
        )

        _run(ec, call_execution, transcript_data)

        ctx = mock_run.call_args.kwargs["call_context"]
        assert ctx is not None
        assert ctx["id"] == str(call_execution.id)
        assert ctx["recording_url"] == "s3://bucket/rec.mp3"
        assert ctx["call_summary"] == "Customer called about order 123."
        assert ctx["duration_seconds"] == 120
        assert ctx["overall_score"] == 8.0


@pytest.mark.django_db
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
class TestVoiceMetricsAndLatencyResolution:
    """Every raw-callData scalar the FE picker exposes resolves on the BE for a voice sim."""

    @patch("simulate.services.test_executor.run_eval_func")
    def test_avg_agent_latency_bare_and_dot_form_resolve(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval(
            {"bare": "avg_agent_latency", "dot": "call.avg_agent_latency"},
            run_test,
            eval_template,
        )

        _run(ec, call_execution, transcript_data)

        m = mock_run.call_args.kwargs["mappings"]
        assert m["bare"] == "8652"
        assert m["dot"] == "8652"

    @patch("simulate.services.test_executor.run_eval_func")
    def test_response_time_ms_and_seconds_resolve(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval(
            {"ms": "response_time_ms", "sec": "response_time"},
            run_test,
            eval_template,
        )

        _run(ec, call_execution, transcript_data)

        m = mock_run.call_args.kwargs["mappings"]
        assert m["ms"] == "1500"
        assert m["sec"] == "1.5"

    @patch("simulate.services.test_executor.run_eval_func")
    def test_voice_interruption_and_wpm_metrics_resolve(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval(
            {
                "uic": "user_interruption_count",
                "uir": "user_interruption_rate",
                "aic": "ai_interruption_count",
                "air": "ai_interruption_rate",
                "uw": "user_wpm",
                "bw": "bot_wpm",
                "tr": "talk_ratio",
            },
            run_test,
            eval_template,
        )

        _run(ec, call_execution, transcript_data)

        m = mock_run.call_args.kwargs["mappings"]
        assert m["uic"] == "2"
        assert m["uir"] == "0.1"
        assert m["aic"] == "1"
        assert m["air"] == "0.05"
        assert m["uw"] == "120.5"
        assert m["bw"] == "150.2"
        assert m["tr"] == "0.45"

    @patch("simulate.services.test_executor.run_eval_func")
    def test_cost_and_provider_resolve(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval(
            {
                "cost": "cost_cents",
                "customer_cost": "customer_cost_cents",
                "prov": "provider",
                "dot_prov": "call.provider",
            },
            run_test,
            eval_template,
        )

        _run(ec, call_execution, transcript_data)

        m = mock_run.call_args.kwargs["mappings"]
        assert m["cost"] == "250"
        assert m["customer_cost"] == "180"
        assert m["prov"] == "vapi"
        assert m["dot_prov"] == "vapi"


@pytest.mark.django_db
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
class TestChatMetricsResolution:
    """Chat metrics from conversation_metrics_data resolve under both bare and dot form."""

    @patch("simulate.services.test_executor.run_eval_func")
    def test_chat_token_and_turn_metrics_resolve_bare(
        self,
        mock_run,
        run_test,
        chat_call_execution,
        transcript_data,
        eval_template,
    ):
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval(
            {
                "tt": "total_tokens",
                "it": "input_tokens",
                "ot": "output_tokens",
                "tc": "turn_count",
                "atp": "agent_talk_percentage",
                "csat": "csat_score",
                "lat": "avg_latency_ms",
            },
            run_test,
            eval_template,
        )

        _run(ec, chat_call_execution, transcript_data)

        m = mock_run.call_args.kwargs["mappings"]
        assert m["tt"] == "1800"
        assert m["it"] == "1100"
        assert m["ot"] == "700"
        assert m["tc"] == "8"
        assert m["atp"] == "50.0"
        assert m["csat"] == "4.0"
        assert m["lat"] == "320.0"

    @patch("simulate.services.test_executor.run_eval_func")
    def test_chat_metrics_resolve_dot_form(
        self,
        mock_run,
        run_test,
        chat_call_execution,
        transcript_data,
        eval_template,
    ):
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval(
            {
                "tt": "call.total_tokens",
                "csat": "call.csat_score",
                "lat": "call.avg_latency_ms",
            },
            run_test,
            eval_template,
        )

        _run(ec, chat_call_execution, transcript_data)

        m = mock_run.call_args.kwargs["mappings"]
        assert m["tt"] == "1800"
        assert m["csat"] == "4.0"
        assert m["lat"] == "320.0"

    @patch("simulate.services.test_executor.run_eval_func")
    def test_voice_only_metrics_without_chat_equivalent_resolve_empty_on_chat_sim(
        self,
        mock_run,
        run_test,
        chat_call_execution,
        transcript_data,
        eval_template,
    ):
        """Metrics with no chat-side equivalent (WPM, interruption counts,
        stop-time-after-interruption) resolve to empty string on chat sims,
        not a mismatch error. Latency and talk metrics DO have chat equivalents
        and fall back separately.
        """
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval(
            {
                "uw": "user_wpm",
                "bw": "bot_wpm",
                "uic": "user_interruption_count",
                "stop": "avg_stop_time_after_interruption_ms",
            },
            run_test,
            eval_template,
        )

        _run(ec, chat_call_execution, transcript_data)

        m = mock_run.call_args.kwargs["mappings"]
        assert m["uw"] == ""
        assert m["bw"] == ""
        assert m["uic"] == ""
        assert m["stop"] == ""

    @patch("simulate.services.test_executor.run_eval_func")
    def test_chat_only_metrics_resolve_empty_on_voice_sim_with_no_metrics(
        self,
        mock_run,
        run_test,
        transcript_data,
        eval_template,
        agent_version,
        test_execution,
        scenario,
    ):
        """Voice sim with no conversation_metrics_data resolves chat metrics to empty."""
        ce = CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number="+15551230000",
            status=CallExecution.CallStatus.COMPLETED,
            agent_version=agent_version,
            recording_url="s3://bucket/rec.mp3",
            simulation_call_type=CallExecution.SimulationCallType.VOICE,
        )
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval(
            {"tt": "total_tokens", "csat": "csat_score"},
            run_test,
            eval_template,
        )

        _run(ec, ce, transcript_data)

        m = mock_run.call_args.kwargs["mappings"]
        assert m["tt"] == ""
        assert m["csat"] == ""


@pytest.mark.django_db
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
class TestGenericDottedPathResolution:
    """Arbitrary-depth walker: dicts, list indices, and mismatch fall-through."""

    @patch("simulate.services.test_executor.run_eval_func")
    def test_deep_dict_path_customer_cost_breakdown_llm_cost(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval(
            {"cost": "customer_cost_breakdown.llm.cost"}, run_test, eval_template
        )

        _run(ec, call_execution, transcript_data)

        assert mock_run.call_args.kwargs["mappings"]["cost"] == "0.039254"

    @patch("simulate.services.test_executor.run_eval_func")
    def test_deep_dict_path_with_call_prefix_matches_bare(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval(
            {
                "a": "call.customer_cost_breakdown.stt.cost",
                "b": "customer_cost_breakdown.stt.cost",
            },
            run_test,
            eval_template,
        )

        _run(ec, call_execution, transcript_data)

        m = mock_run.call_args.kwargs["mappings"]
        assert m["a"] == m["b"] == "0.01405"

    @patch("simulate.services.test_executor.run_eval_func")
    def test_camelcase_leaf_key_customer_cost_breakdown_llm_prompt_tokens(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval(
            {"pt": "customer_cost_breakdown.llm.promptTokens"}, run_test, eval_template
        )

        _run(ec, call_execution, transcript_data)

        assert mock_run.call_args.kwargs["mappings"]["pt"] == "18667"

    @patch("simulate.services.test_executor.run_eval_func")
    def test_nested_dict_path_customer_latency_system_metrics(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval(
            {"lat": "customer_latency_metrics.systemMetrics.overall_latency"},
            run_test,
            eval_template,
        )

        _run(ec, call_execution, transcript_data)

        assert mock_run.call_args.kwargs["mappings"]["lat"] == "850"

    @patch("simulate.services.test_executor.run_eval_func")
    def test_list_index_path_tool_outputs_by_index(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval(
            {
                "first": "tool_outputs.0.name",
                "second_dur": "tool_outputs.1.duration_ms",
            },
            run_test,
            eval_template,
        )

        _run(ec, call_execution, transcript_data)

        m = mock_run.call_args.kwargs["mappings"]
        assert m["first"] == "search"
        assert m["second_dur"] == "88"

    @patch("simulate.services.test_executor.run_eval_func")
    def test_list_index_then_dict_then_dict_deeper_path(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval(
            {"status": "tool_outputs.0.result.status"}, run_test, eval_template
        )

        _run(ec, call_execution, transcript_data)

        assert mock_run.call_args.kwargs["mappings"]["status"] == "ok"

    @patch("simulate.services.test_executor.run_eval_func")
    def test_arbitrary_depth_walking_stays_correct(
        self,
        mock_run,
        run_test,
        transcript_data,
        eval_template,
        test_execution,
        scenario,
        agent_version,
    ):
        deep = {"a": {"b": {"c": {"d": {"e": {"f": {"g": {"h": {"i": {"j": 42}}}}}}}}}}
        ce = CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            status=CallExecution.CallStatus.COMPLETED,
            agent_version=agent_version,
            simulation_call_type=CallExecution.SimulationCallType.VOICE,
            customer_cost_breakdown=deep,
        )
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval(
            {"leaf": "customer_cost_breakdown.a.b.c.d.e.f.g.h.i.j"},
            run_test,
            eval_template,
        )

        _run(ec, ce, transcript_data)

        assert mock_run.call_args.kwargs["mappings"]["leaf"] == "42"

    @patch("simulate.services.test_executor.run_eval_func")
    def test_missing_intermediate_key_resolves_to_empty(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval(
            {"missing": "customer_cost_breakdown.no_such_key.cost"},
            run_test,
            eval_template,
        )

        _run(ec, call_execution, transcript_data)

        assert mock_run.call_args.kwargs["mappings"]["missing"] == ""

    @patch("simulate.services.test_executor.run_eval_func")
    def test_out_of_range_list_index_resolves_to_empty(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval({"missing": "tool_outputs.99.name"}, run_test, eval_template)

        _run(ec, call_execution, transcript_data)

        assert mock_run.call_args.kwargs["mappings"]["missing"] == ""

    @patch("simulate.services.test_executor.run_eval_func")
    def test_unrecognised_head_falls_through_to_mismatch_error(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval(
            {"x": "this_field_does_not_exist_on_model.foo.bar"},
            run_test,
            eval_template,
        )

        with pytest.raises(Exception):
            _run(ec, call_execution, transcript_data)


@pytest.mark.django_db
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
class TestWalkerAttributeSafety:
    """Dunder / private / callable attrs must not resolve; user paths cannot pivot into module globals."""

    @patch("simulate.services.test_executor.run_eval_func")
    def test_dunder_class_globals_settings_secret_key_does_not_resolve(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        ec = _make_eval(
            {"x": "call.__class__.__init__.__globals__.settings.SECRET_KEY"},
            run_test,
            eval_template,
        )
        with pytest.raises(Exception):
            _run(ec, call_execution, transcript_data)

    @patch("simulate.services.test_executor.run_eval_func")
    def test_dunder_dict_does_not_resolve(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        ec = _make_eval({"x": "call.__dict__"}, run_test, eval_template)
        with pytest.raises(Exception):
            _run(ec, call_execution, transcript_data)

    @patch("simulate.services.test_executor.run_eval_func")
    def test_django_private_meta_does_not_resolve(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        ec = _make_eval({"x": "call._meta.app_label"}, run_test, eval_template)
        with pytest.raises(Exception):
            _run(ec, call_execution, transcript_data)

    @patch("simulate.services.test_executor.run_eval_func")
    def test_django_private_state_does_not_resolve(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        ec = _make_eval({"x": "call._state.db"}, run_test, eval_template)
        with pytest.raises(Exception):
            _run(ec, call_execution, transcript_data)

    @patch("simulate.services.test_executor.run_eval_func")
    def test_objects_manager_callable_does_not_resolve(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        ec = _make_eval({"x": "call.objects.all"}, run_test, eval_template)
        with pytest.raises(Exception):
            _run(ec, call_execution, transcript_data)

    @patch("simulate.services.test_executor.run_eval_func")
    def test_save_method_does_not_resolve(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        ec = _make_eval({"x": "call.save"}, run_test, eval_template)
        with pytest.raises(Exception):
            _run(ec, call_execution, transcript_data)


@pytest.mark.django_db
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
class TestSubjectDispatchRobustness:
    """Walker resolves against any subject root and coerces snake_case <-> camelCase per segment."""

    @patch("simulate.services.test_executor.run_eval_func")
    def test_agent_version_snapshot_deep_path_via_subject_prefix(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval(
            {"desc": "agent_version.configuration_snapshot.description"},
            run_test,
            eval_template,
        )

        _run(ec, call_execution, transcript_data)

        assert (
            mock_run.call_args.kwargs["mappings"]["desc"] == "You are a helpful agent."
        )

    @patch("simulate.services.test_executor.run_eval_func")
    def test_persona_bare_attribute_via_subject_prefix(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval({"vp": "persona.voice_provider"}, run_test, eval_template)

        _run(ec, call_execution, transcript_data)

        assert mock_run.call_args.kwargs["mappings"]["vp"] == "elevenlabs"

    @patch("simulate.services.test_executor.run_eval_func")
    def test_simulation_bare_attribute_via_subject_prefix(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval({"src": "simulation.source_type"}, run_test, eval_template)

        _run(ec, call_execution, transcript_data)

        # source_type is a CharField on RunTest; walker returns its default.
        assert mock_run.call_args.kwargs["mappings"]["src"] == str(run_test.source_type)

    @patch("simulate.services.test_executor.run_eval_func")
    def test_bare_head_on_non_call_subject_falls_through_to_agent_version(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        """Bare head unknown to `call` / `agent` falls through to `agent_version` via subject iteration."""
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval(
            {"desc": "configuration_snapshot.description"},
            run_test,
            eval_template,
        )

        _run(ec, call_execution, transcript_data)

        assert (
            mock_run.call_args.kwargs["mappings"]["desc"] == "You are a helpful agent."
        )

    @patch("simulate.services.test_executor.run_eval_func")
    def test_camelcase_head_coerces_to_snake_case_call_attribute(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        """FE-emitted `customerCostBreakdown.llm.cost` resolves the same as
        the snake_case BE field name `customer_cost_breakdown.llm.cost`."""
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval(
            {"cost": "customerCostBreakdown.llm.cost"}, run_test, eval_template
        )

        _run(ec, call_execution, transcript_data)

        assert mock_run.call_args.kwargs["mappings"]["cost"] == "0.039254"

    @patch("simulate.services.test_executor.run_eval_func")
    def test_snake_case_leaf_coerces_to_camelcase_dict_key(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        """Snake-case leaf coerces to camelCase payload key, including under a `call.` prefix."""
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval(
            {
                "lat": "customer_latency_metrics.system_metrics.overall_latency",
                "tokens": "call.customer_cost_breakdown.llm.prompt_tokens",
            },
            run_test,
            eval_template,
        )

        _run(ec, call_execution, transcript_data)

        mappings = mock_run.call_args.kwargs["mappings"]
        assert mappings["lat"] == "850"
        assert mappings["tokens"] == "18667"

    @patch("simulate.temporal.activities.xl.close_old_connections", lambda: None)
    def test_walker_branch_runs_on_xl_temporal_activity_path(
        self, run_test, call_execution, transcript_data, eval_template
    ):
        """Regression guard: exercises xl.py's `_run_single_evaluation` (test_executor path is the wider suite)."""
        from model_hub.views.utils import evals as evals_mod

        with patch.object(
            evals_mod, "run_eval_func", return_value=_SUCCESS_STUB
        ) as mock_run:
            ec = _make_eval(
                {"cost": "customer_cost_breakdown.llm.cost"},
                run_test,
                eval_template,
            )

            _run_xl(ec, call_execution, transcript_data)

        assert mock_run.call_args.kwargs["mappings"]["cost"] == "0.039254"


@pytest.mark.django_db
@patch("simulate.temporal.activities.xl.close_old_connections", lambda: None)
def test_xl_error_write_stamps_failed_status(
    run_test, call_execution, transcript_data, eval_template
):
    """``xl.py::_run_single_evaluation``'s generic-exception write actually
    runs and stamps ``"status": StatusType.FAILED.value`` on the row it
    writes -- and that row does not seal under ``has_stored_verdict``. This
    drives the real function through its real error path, so the writer and
    the predicate are tied together by a test that can go red if either
    drifts.
    """
    from model_hub.views.utils import evals as evals_mod

    ec = _make_eval({"x": "call.transcript"}, run_test, eval_template)
    with patch.object(evals_mod, "run_eval_func", side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError):
            _run_xl(ec, call_execution, transcript_data)

    call_execution.refresh_from_db()
    row = call_execution.eval_outputs[str(ec.id)]
    assert row["status"] == StatusType.FAILED.value
    assert has_stored_verdict(call_execution, ec.id) is False


_JUDGE_TEXT = "synthetic-provider-body-7f3a"


def _assert_failure_keeps_judge_text_out(call_execution, ec, logs):
    from model_hub.views.utils.evals import EVALUATION_FAILED_REASON

    call_execution.refresh_from_db()
    row = call_execution.eval_outputs[str(ec.id)]
    assert row["reason"] == EVALUATION_FAILED_REASON
    assert _JUDGE_TEXT not in repr(call_execution.eval_outputs)
    assert _JUDGE_TEXT not in repr(logs)
    [failed] = [e for e in logs if e.get("event") == "simulate_evaluation_failed"]
    assert failed["error_type"] == "ValueError"
    assert not [e for e in logs if e.get("exc_info")]


@pytest.mark.django_db
@patch("simulate.temporal.activities.xl.close_old_connections", lambda: None)
def test_xl_failure_records_a_fixed_reason_and_logs_only_the_class(
    run_test, call_execution, transcript_data, eval_template
):
    from structlog.testing import capture_logs

    from model_hub.views.utils import evals as evals_mod

    ec = _make_eval({"x": "call.transcript"}, run_test, eval_template)
    error = ValueError(f"provider replied 500: {_JUDGE_TEXT}")
    with capture_logs() as logs:
        with patch.object(evals_mod, "run_eval_func", side_effect=error):
            with pytest.raises(ValueError):
                _run_xl(ec, call_execution, transcript_data)

    _assert_failure_keeps_judge_text_out(call_execution, ec, logs)


@pytest.mark.django_db
@patch("simulate.temporal.activities.xl.close_old_connections", lambda: None)
def test_xl_credit_failure_records_the_fixed_credit_message_not_the_returned_text(
    run_test, call_execution, transcript_data, eval_template
):
    from model_hub.views.utils import evals as evals_mod
    from tfc.utils.error_codes import get_error_message

    ec = _make_eval({"x": "call.transcript"}, run_test, eval_template)
    returned = f"insufficient_credits: {_JUDGE_TEXT}"
    with patch.object(evals_mod, "run_eval_func", return_value=returned):
        with pytest.raises(ValueError):
            _run_xl(ec, call_execution, transcript_data)

    call_execution.refresh_from_db()
    row = call_execution.eval_outputs[str(ec.id)]
    assert row["reason"] == get_error_message("INSUFFICIENT_CREDITS")
    assert _JUDGE_TEXT not in repr(call_execution.eval_outputs)


@pytest.mark.django_db
@patch("simulate.temporal.activities.xl.close_old_connections", lambda: None)
def test_xl_loop_logs_only_the_class_of_a_failed_eval(
    run_test, call_execution, transcript_data, eval_template, capsys
):
    from structlog.testing import capture_logs

    from model_hub.views.utils import evals as evals_mod
    from simulate.temporal.activities import xl

    ec = _make_eval({"x": "call.transcript"}, run_test, eval_template)
    error = ValueError(f"provider replied 500: {_JUDGE_TEXT}")
    with capture_logs() as logs:
        with (
            patch.object(xl, "_build_transcript_data", return_value=transcript_data),
            patch.object(evals_mod, "run_eval_func", side_effect=error),
        ):
            xl._run_evaluations_standalone(call_execution, [ec.id])

    _assert_failure_keeps_judge_text_out(call_execution, ec, logs)
    [looped] = [e for e in logs if e.get("event") == "simulate_evaluation_loop_failed"]
    assert looped["error_type"] == "ValueError"
    captured = capsys.readouterr()
    assert _JUDGE_TEXT not in captured.out
    assert _JUDGE_TEXT not in captured.err


@pytest.mark.django_db
@pytest.mark.requires_ee
def test_xl_tool_eval_failure_records_a_fixed_reason_and_logs_only_the_class(
    test_execution, chat_call_execution, agent_definition, capsys
):
    """The tool-call judge raises on the Temporal path: the tool column stores
    the fixed reason and the log names only the error class."""
    from structlog.testing import capture_logs

    from model_hub.views.utils.evals import EVALUATION_FAILED_REASON
    from simulate.temporal.activities import xl
    from tfc.constants.api_calls import APICallStatusChoices

    agent_definition.agent_type = AgentDefinition.AgentTypeChoices.TEXT
    agent_definition.save(update_fields=["agent_type"])
    error = RuntimeError(f"provider replied 500: {_JUDGE_TEXT}")
    logged_call = SimpleNamespace(status=APICallStatusChoices.PROCESSING.value)
    with (
        capture_logs() as logs,
        patch("ee.agenthub.tool_eval_agent.tool_eval_agent.ToolEvalAgent") as judge,
        patch("ee.agenthub.tool_eval_agent.adapters.ChatToolCallAdapter"),
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=SimpleNamespace(allowed=True),
        ),
        patch(
            "ee.usage.utils.usage_entries.log_and_deduct_cost_for_api_request",
            return_value=logged_call,
        ),
    ):
        agent = judge.return_value
        agent.llm = SimpleNamespace(model_name="synthetic-judge", cost={})
        agent.evaluate_tool_calls.return_value = {
            "tool_calls_data": [{"tool_name": "lookup_order", "tool_call_id": "c1"}],
            "conversation_context": [],
        }
        agent._evaluate_single_tool_call.side_effect = error
        xl._run_tool_evaluation_standalone(chat_call_execution, test_execution)

    agent._evaluate_single_tool_call.assert_called_once()
    chat_call_execution.refresh_from_db()
    [stored] = chat_call_execution.tool_outputs.values()
    assert stored["status"] == "failed"
    assert stored["reason"] == EVALUATION_FAILED_REASON
    assert _JUDGE_TEXT not in repr(chat_call_execution.tool_outputs)
    [failed] = [e for e in logs if e.get("event") == "simulate_tool_evaluation_failed"]
    assert failed["error_type"] == "RuntimeError"
    assert failed["exception_traceback"][0]["error_type"] == "RuntimeError"
    assert _JUDGE_TEXT not in repr(logs)
    assert not [e for e in logs if e.get("exc_info")]
    captured = capsys.readouterr()
    assert _JUDGE_TEXT not in captured.out
    assert _JUDGE_TEXT not in captured.err


@pytest.mark.django_db
@pytest.mark.requires_ee
def test_xl_tool_eval_run_failure_logs_only_the_class(
    test_execution, chat_call_execution, agent_definition, capsys
):
    """An error outside the per-call judge step, here while the judge reads the
    transcript, reaches the run's last handler: its log names only the error
    class, and nothing prints the error's text or a traceback."""
    from structlog.testing import capture_logs

    from simulate.temporal.activities import xl

    agent_definition.agent_type = AgentDefinition.AgentTypeChoices.TEXT
    agent_definition.save(update_fields=["agent_type"])
    error = RuntimeError(f"provider replied 500: {_JUDGE_TEXT}")
    with (
        capture_logs() as logs,
        patch("ee.agenthub.tool_eval_agent.tool_eval_agent.ToolEvalAgent") as judge,
        patch("ee.agenthub.tool_eval_agent.adapters.ChatToolCallAdapter"),
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=SimpleNamespace(allowed=True),
        ),
    ):
        agent = judge.return_value
        agent.llm = SimpleNamespace(model_name="synthetic-judge", cost={})
        agent.evaluate_tool_calls.side_effect = error
        xl._run_tool_evaluation_standalone(chat_call_execution, test_execution)

    agent.evaluate_tool_calls.assert_called_once()
    [failed] = [
        e for e in logs if e.get("event") == "simulate_tool_evaluation_run_failed"
    ]
    assert failed["error_type"] == "RuntimeError"
    assert failed["exception_traceback"][0]["error_type"] == "RuntimeError"
    assert _JUDGE_TEXT not in repr(logs)
    assert not [e for e in logs if e.get("exc_info")]
    captured = capsys.readouterr()
    assert _JUDGE_TEXT not in captured.out
    assert _JUDGE_TEXT not in captured.err


@pytest.mark.django_db
@patch("simulate.temporal.activities.xl.close_old_connections", lambda: None)
def test_xl_mismatch_error_write_stamps_failed_status(
    run_test, call_execution, transcript_data, eval_template
):
    """``xl.py::_run_single_evaluation``'s column-mismatch write also stamps
    ``"status": StatusType.FAILED.value``, but its ``raise ValueError`` is
    inside the same ``try`` the generic-exception ``except`` wraps, so
    whatever it writes is immediately overwritten by that second write on
    the way out -- the final persisted row alone can't show whether the
    first write's stamp existed. A spy on ``call_execution.save`` (wraps the
    real save) captures a deep copy of ``eval_outputs`` at each save call, so
    the first snapshot is exactly what the mismatch branch wrote, before the
    second write clobbers it.

    A mapping value that is a syntactically valid UUID but matches no real
    ``Column`` reaches the "not available in the test scenario(s)" message
    without raising anywhere upstream.
    """
    ec = _make_eval({"x": str(uuid.uuid4())}, run_test, eval_template)

    saved_snapshots = []
    real_save = CallExecution.save

    def _spy_save(self, *args, **kwargs):
        if self.pk == call_execution.pk:
            saved_snapshots.append(copy.deepcopy(self.eval_outputs))
        return real_save(self, *args, **kwargs)

    with patch.object(CallExecution, "save", autospec=True, side_effect=_spy_save):
        with pytest.raises(ValueError):
            _run_xl(ec, call_execution, transcript_data)

    assert len(saved_snapshots) == 2, (
        "expected exactly two call_execution.save() calls: the mismatch "
        "branch's write (xl.py:959) and the generic-exception write "
        "(xl.py:1091) that re-raises and overwrites it"
    )
    mismatch_row = saved_snapshots[0][str(ec.id)]
    assert mismatch_row["status"] == StatusType.FAILED.value
    assert (
        has_stored_verdict(SimpleNamespace(eval_outputs=saved_snapshots[0]), ec.id)
        is False
    )

    # The final, persisted row (the second, generic-exception write) also
    # stamps status and also does not seal -- proves xl.py:1091 independently
    # of test_xl_error_write_stamps_failed_status's success-path setup.
    call_execution.refresh_from_db()
    final_row = call_execution.eval_outputs[str(ec.id)]
    assert final_row["status"] == StatusType.FAILED.value
    assert has_stored_verdict(call_execution, ec.id) is False
    # The message that says which column to fix is the backend's own text, so
    # the final write keeps it.
    assert "Column mapping mismatch" in final_row["reason"]


@pytest.mark.django_db
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
class TestComputedSerializerFieldsInContext:
    """FE-dropdown vs BE-resolver parity for computed / aliased serializer fields."""

    @patch("simulate.services.test_executor.run_eval_func")
    def test_bare_head_call_type_resolves_to_serializer_computed_value(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        """FE dropdown emits `call_type`; must resolve via get_call_type (computed, not a model attr)."""
        mock_run.return_value = _SUCCESS_STUB
        call_execution.call_metadata = {"call_direction": "outbound"}
        call_execution.save(update_fields=["call_metadata"])
        ec = _make_eval({"ct": "call_type"}, run_test, eval_template)

        _run(ec, call_execution, transcript_data)

        assert mock_run.call_args.kwargs["mappings"]["ct"] == "Outbound"

    @patch("simulate.services.test_executor.run_eval_func")
    def test_bare_head_call_type_defaults_to_inbound_without_metadata(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval({"ct": "call_type"}, run_test, eval_template)

        _run(ec, call_execution, transcript_data)

        assert mock_run.call_args.kwargs["mappings"]["ct"] == "Inbound"

    @patch("simulate.services.test_executor.run_eval_func")
    def test_bare_head_duration_resolves_from_duration_seconds_for_voice(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        """Voice sim: get_duration returns duration_seconds."""
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval({"d": "duration"}, run_test, eval_template)

        _run(ec, call_execution, transcript_data)

        assert mock_run.call_args.kwargs["mappings"]["d"] == "120"

    @patch("simulate.services.test_executor.run_eval_func")
    def test_bare_head_audio_url_resolves_from_recording_url(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        """FE dropdown emits `audio_url`; ctx must alias to CallExecution.recording_url."""
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval({"a": "audio_url"}, run_test, eval_template)

        _run(ec, call_execution, transcript_data)

        assert mock_run.call_args.kwargs["mappings"]["a"] == "s3://bucket/rec.mp3"

    @patch("simulate.services.test_executor.run_eval_func")
    def test_serializer_alias_bareheads_resolve_via_ctx(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        """Serializer FK-chain aliases resolve via explicit ctx (walker cannot bridge the rename)."""
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval(
            {
                "sa": "simulator_agent_name",
                "ad": "agent_definition_used_name",
                "sc": "scenario",
            },
            run_test,
            eval_template,
        )

        _run(ec, call_execution, transcript_data)

        mappings = mock_run.call_args.kwargs["mappings"]
        assert mappings["sa"] == "Test Simulator"
        assert mappings["ad"] == "Test Agent"
        assert mappings["sc"] == "Test Scenario"

    @patch("simulate.temporal.activities.xl.close_old_connections", lambda: None)
    def test_computed_fields_reach_xl_temporal_activity_path(
        self, run_test, call_execution, transcript_data, eval_template
    ):
        """Regression guard: computed-field ctx entries reach the temporal path too."""
        from model_hub.views.utils import evals as evals_mod

        with patch.object(
            evals_mod, "run_eval_func", return_value=_SUCCESS_STUB
        ) as mock_run:
            ec = _make_eval(
                {"ct": "call_type", "d": "duration", "a": "audio_url"},
                run_test,
                eval_template,
            )

            _run_xl(ec, call_execution, transcript_data)

        mappings = mock_run.call_args.kwargs["mappings"]
        assert mappings["ct"] == "Inbound"
        assert mappings["d"] == "120"
        assert mappings["a"] == "s3://bucket/rec.mp3"

    @patch("simulate.services.test_executor.run_eval_func")
    def test_scenario_columns_value_resolves_via_computed_subject(
        self,
        mock_run,
        run_test,
        call_execution,
        transcript_data,
        eval_template,
        dataset_for_scenario,
    ):
        """Walker traversal on the scenario_columns subject; shape drift on get_scenario_columns fails here."""
        mock_run.return_value = _SUCCESS_STUB
        row = Row.objects.filter(dataset=dataset_for_scenario).first()
        call_execution.call_metadata = {"row_id": str(row.id)}
        call_execution.save(update_fields=["call_metadata"])
        ec = _make_eval(
            {"col": "scenario_columns.situation.value"}, run_test, eval_template
        )

        _run(ec, call_execution, transcript_data)

        assert mock_run.call_args.kwargs["mappings"]["col"] == "row value"

    @patch("simulate.services.test_executor.run_eval_func")
    def test_scenario_info_dot_paths_resolve_via_alias(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        """`scenario.info.<field>` alias-table resolution (Scenarios has no `info` attr for the walker)."""
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval(
            {
                "sn": "scenario.info.name",
                "sd": "scenario.info.description",
                "st": "scenario.info.type",
                "ss": "scenario.info.source",
            },
            run_test,
            eval_template,
        )

        _run(ec, call_execution, transcript_data)

        mappings = mock_run.call_args.kwargs["mappings"]
        assert mappings["sn"] == "Test Scenario"
        assert mappings["sd"] == "Test scenario"
        assert mappings["st"] == str(call_execution.scenario.scenario_type)
        assert mappings["ss"] == "Test source"

    @patch("simulate.services.test_executor.run_eval_func")
    def test_context_build_survives_call_metadata_none(
        self, mock_run, run_test, call_execution, transcript_data, eval_template
    ):
        """In-memory `call.call_metadata=None` must not crash ctx build."""
        mock_run.return_value = _SUCCESS_STUB
        # In-memory-only None; DB constraint would reject save.
        call_execution.call_metadata = None
        ec = _make_eval({"s": "call.summary"}, run_test, eval_template)

        _run(ec, call_execution, transcript_data)

        assert (
            mock_run.call_args.kwargs["mappings"]["s"]
            == "Customer called about order 123."
        )

    @patch("simulate.services.test_executor.run_eval_func")
    def test_chat_sim_voice_labeled_metrics_fall_back_to_conv_metrics(
        self, mock_run, run_test, chat_call_execution, transcript_data, eval_template
    ):
        """Chat sim: voice-labeled latency + talk_ratio resolve via conv_metrics fallback."""
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval(
            {
                "rt_ms": "response_time_ms",
                "rt": "response_time",
                "aal_ms": "avg_agent_latency_ms",
                "aal": "avg_agent_latency",
                "tr": "talk_ratio",
                "atp": "agent_talk_percentage",
            },
            run_test,
            eval_template,
        )

        _run(ec, chat_call_execution, transcript_data)

        m = mock_run.call_args.kwargs["mappings"]
        # chat_call_execution: conv_metrics.avg_latency_ms=320.0, agent_talk_percentage=50.0
        assert m["rt_ms"] == m["aal_ms"] == m["aal"] == "320.0"
        assert m["rt"] == "0.32"
        assert m["tr"] == "0.5"  # 50.0 / 100
        assert m["atp"] == "50.0"

    @patch("simulate.services.test_executor.run_eval_func")
    def test_voice_sim_chat_labeled_metrics_fall_back_to_model_fields(
        self,
        mock_run,
        run_test,
        transcript_data,
        eval_template,
        test_execution,
        scenario,
        agent_version,
    ):
        """Voice sim without conv_metrics: chat-labeled fields fall back to model."""
        ce = CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            agent_version=agent_version,
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.VOICE,
            avg_agent_latency_ms=8652,
            talk_ratio=0.62,
            overall_score=7,
        )
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval(
            {
                "lat": "avg_latency_ms",
                "atp": "agent_talk_percentage",
                "c": "csat_score",
            },
            run_test,
            eval_template,
        )

        _run(ec, ce, transcript_data)

        m = mock_run.call_args.kwargs["mappings"]
        assert m["lat"] == "8652"
        assert m["atp"] == "62.0"  # 0.62 * 100
        assert m["c"] == "7"

    @patch("simulate.services.test_executor.run_eval_func")
    def test_chat_sim_zero_valued_metrics_survive_fallback(
        self,
        mock_run,
        run_test,
        transcript_data,
        eval_template,
        test_execution,
        scenario,
        agent_version,
    ):
        """A legitimate 0 / 0.0 / 0-ms on the primary source must not be
        clobbered by the cross-modality fallback. If someone rewrites
        `is not None` -> `or` this test fails loudly."""
        ce = CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            agent_version=agent_version,
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            response_time_ms=0,
            avg_agent_latency_ms=0,
            talk_ratio=0.0,
            overall_score=7,
            conversation_metrics_data={
                "avg_latency_ms": 320.0,
                "agent_talk_percentage": 50.0,
                "csat_score": 4.0,
            },
        )
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval(
            {
                "rt_ms": "response_time_ms",
                "aal_ms": "avg_agent_latency_ms",
                "tr": "talk_ratio",
            },
            run_test,
            eval_template,
        )

        _run(ec, ce, transcript_data)

        m = mock_run.call_args.kwargs["mappings"]
        # Primary source is 0/0.0; must NOT fall through to 320/50.0/0.5.
        assert m["rt_ms"] == "0"
        assert m["aal_ms"] == "0"
        assert m["tr"] == "0.0"

    @patch("simulate.services.test_executor.run_eval_func")
    def test_voice_sim_zero_valued_metrics_survive_fallback(
        self,
        mock_run,
        run_test,
        transcript_data,
        eval_template,
        test_execution,
        scenario,
        agent_version,
    ):
        """Chat-side keys with a legitimate 0 on the conv_metrics side must
        not fall through to the voice-side model field."""
        ce = CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            agent_version=agent_version,
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.VOICE,
            avg_agent_latency_ms=8652,
            talk_ratio=0.62,
            overall_score=7,
            conversation_metrics_data={
                "avg_latency_ms": 0.0,
                "agent_talk_percentage": 0.0,
                "csat_score": 0.0,
            },
        )
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval(
            {
                "lat": "avg_latency_ms",
                "atp": "agent_talk_percentage",
                "c": "csat_score",
            },
            run_test,
            eval_template,
        )

        _run(ec, ce, transcript_data)

        m = mock_run.call_args.kwargs["mappings"]
        # Conv-metrics is 0.0; must NOT fall through to 8652/62.0/7.
        assert m["lat"] == "0.0"
        assert m["atp"] == "0.0"
        assert m["c"] == "0.0"

    @patch("simulate.services.test_executor.run_eval_func")
    def test_scenario_graph_node_resolves_via_computed_subject(
        self,
        mock_run,
        run_test,
        call_execution,
        transcript_data,
        eval_template,
        scenario,
        organization,
    ):
        """`scenario_graph.nodes.<i>.<field>` exercises get_scenario_graph inline call."""
        from simulate.models.scenario_graph import ScenarioGraph

        mock_run.return_value = _SUCCESS_STUB
        ScenarioGraph.objects.create(
            scenario=scenario,
            organization=organization,
            name="Test Graph",
            is_active=True,
            graph_config={
                "graph_data": {
                    "nodes": [
                        {"id": "n1", "type": "intent", "data": {"label": "Greet"}}
                    ],
                    "edges": [],
                }
            },
        )
        ec = _make_eval({"nt": "scenario_graph.nodes.0.type"}, run_test, eval_template)

        _run(ec, call_execution, transcript_data)

        assert mock_run.call_args.kwargs["mappings"]["nt"] == "intent"

    @patch("simulate.services.test_executor.run_eval_func")
    def test_subject_build_failure_leaves_ctx_usable(
        self,
        mock_run,
        run_test,
        call_execution,
        transcript_data,
        eval_template,
        monkeypatch,
    ):
        """Serializer exception in subject builder falls back to {}, ctx stays usable."""
        from simulate.serializers.test_execution import CallExecutionDetailSerializer

        def _boom(self, obj):
            raise RuntimeError("simulated serializer failure")

        monkeypatch.setattr(
            CallExecutionDetailSerializer, "get_scenario_columns", _boom
        )
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval(
            {"a": "call.summary", "b": "scenario_columns.persona.value"},
            run_test,
            eval_template,
        )

        _run(ec, call_execution, transcript_data)

        m = mock_run.call_args.kwargs["mappings"]
        assert m["a"] == "Customer called about order 123."
        assert m["b"] == ""  # scenario_columns subject fell back to {}


@pytest.mark.django_db
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
class TestRecordingSlotAvailability:
    """An eval variable mapped to a recording the call has no audio for (e.g.
    stereo / per-channel on a call that only has a combined recording) fails
    with an actionable message naming the available recordings, instead of the
    eval engine's opaque 'No input received for <var>'."""

    # Combined-only shape: only the mono combined recording exists.
    _COMBINED_ONLY = {
        "transcript": "agent: hi\ncustomer: hello",
        "voice_recording": "s3://bucket/combined.mp3",
        "assistant_recording": "",
        "customer_recording": "",
        "stereo_recording": "",
        "user_chat_transcript": "",
        "assistant_chat_transcript": "",
    }

    @patch("simulate.services.test_executor.run_eval_func")
    def test_empty_stereo_slot_raises_actionable_error(
        self, mock_run, run_test, call_execution, eval_template
    ):
        ec = _make_eval({"output": "call.stereo_recording"}, run_test, eval_template)

        with pytest.raises(ValueError, match="only has a combined recording"):
            _run(ec, call_execution, dict(self._COMBINED_ONLY))

        mock_run.assert_not_called()  # never reaches the eval engine
        ec.refresh_from_db()
        assert ec.status == StatusType.FAILED.value
        call_execution.refresh_from_db()
        reason = call_execution.eval_outputs[str(ec.id)]["reason"]
        assert "Available recordings: voice_recording" in reason

    @patch("simulate.services.test_executor.run_eval_func")
    def test_present_combined_recording_resolves_and_runs(
        self, mock_run, run_test, call_execution, eval_template
    ):
        mock_run.return_value = _SUCCESS_STUB
        ec = _make_eval({"output": "call.voice_recording"}, run_test, eval_template)

        _run(ec, call_execution, dict(self._COMBINED_ONLY))

        assert (
            mock_run.call_args.kwargs["mappings"]["output"]
            == "s3://bucket/combined.mp3"
        )

    @patch("simulate.temporal.activities.xl.close_old_connections", lambda: None)
    def test_empty_stereo_slot_raises_on_xl_temporal_path(
        self, run_test, call_execution, eval_template
    ):
        """Same guard on the temporal-activity path (two-sources-of-truth)."""
        from model_hub.views.utils import evals as evals_mod

        ec = _make_eval({"output": "call.stereo_recording"}, run_test, eval_template)
        with patch.object(evals_mod, "run_eval_func") as mock_run:
            with pytest.raises(ValueError, match="only has a combined recording"):
                _run_xl(ec, call_execution, dict(self._COMBINED_ONLY))
            mock_run.assert_not_called()


@pytest.mark.django_db
class TestLegacyTranscriptRecordingResolution:
    def test_reads_recordings_from_call_row_and_normalized_provider_data(
        self, call_execution
    ):
        from simulate.temporal.activities.xl import _build_transcript_data

        call_execution.provider_call_data = {
            "vapi": {"usage": {"llm": {"total_tokens": 42}}},
            "livekit": {
                "engine": "livekit",
                "recording": {
                    "assistant": "s3://bucket/assistant.mp3",
                    "customer": "s3://bucket/customer.mp3",
                },
            },
        }
        executor = TestExecutor()
        executor.voice_service_manager = Mock()
        executor.voice_service_manager.get_recording_urls.return_value = {}

        transcript_data = executor._get_call_transcript_data(
            call_execution, url_save_only=True
        )

        assert transcript_data["voice_recording"] == call_execution.recording_url
        assert (
            transcript_data["stereo_recording"] == call_execution.stereo_recording_url
        )
        assert transcript_data["assistant_recording"] == "s3://bucket/assistant.mp3"
        assert transcript_data["customer_recording"] == "s3://bucket/customer.mp3"

        xl_transcript_data = _build_transcript_data(call_execution)
        assert xl_transcript_data["assistant_recording"] == "s3://bucket/assistant.mp3"
        assert xl_transcript_data["customer_recording"] == "s3://bucket/customer.mp3"

    def test_persisted_recordings_do_not_require_voice_provider_client(
        self, call_execution
    ):
        call_execution.provider_call_data = {
            "livekit": {
                "engine": "livekit",
                "recording": {},
            }
        }
        executor = TestExecutor(initialize_voice_service=False)

        transcript_data = executor._get_call_transcript_data(
            call_execution, url_save_only=True
        )

        assert transcript_data["voice_recording"] == call_execution.recording_url
        assert (
            transcript_data["stereo_recording"] == call_execution.stereo_recording_url
        )

    def test_eval_transcript_keeps_the_tested_agent_as_agent_without_direction(
        self, call_execution
    ):
        from simulate.models.test_execution import CallTranscript

        call_execution.provider_call_data = {}
        call_execution.call_metadata = {"call_channel": "livekit"}
        call_execution.save(update_fields=["provider_call_data", "call_metadata"])
        CallTranscript.objects.create(
            call_execution=call_execution,
            speaker_role="assistant",
            content="Hi, how can I help you?",
            start_time_ms=0,
            end_time_ms=1000,
        )
        CallTranscript.objects.create(
            call_execution=call_execution,
            speaker_role="user",
            content="I need a ride.",
            start_time_ms=1500,
            end_time_ms=2500,
        )
        executor = TestExecutor(initialize_voice_service=False)

        transcript_data = executor._get_call_transcript_data(call_execution)

        assert "agent: Hi, how can I help you?" in transcript_data["transcript"]
        assert "customer: I need a ride." in transcript_data["transcript"]

    def test_eval_transcript_shows_a_failed_sealed_tool_call(self, call_execution):
        from simulate.models.test_execution import CallTranscript
        from simulate.temporal.activities.xl import _build_transcript_data

        call_execution.provider_call_data = {
            "livekit": {
                "tool_calls": [
                    {
                        "name": "track_parcel",
                        "arguments": {"tracking_number": "TRK123456"},
                        "result": "HTTP 405: Axios Error",
                        "ok": False,
                        "error": "HTTP 405: Request failed with status code 405",
                        "refused": False,
                    },
                    {
                        "name": "open_claim",
                        "arguments": {},
                        "result": {"claim_id": "c-1"},
                        "ok": True,
                        "error": "",
                        "refused": False,
                    },
                ]
            }
        }
        call_execution.call_metadata = {"call_channel": "livekit"}
        call_execution.save(update_fields=["provider_call_data", "call_metadata"])
        CallTranscript.objects.create(
            call_execution=call_execution,
            speaker_role="assistant",
            content="Sorry, I hit a technical issue.",
            start_time_ms=0,
            end_time_ms=1000,
        )
        executor = TestExecutor(initialize_voice_service=False)

        for transcript in (
            executor._get_call_transcript_data(call_execution)["transcript"],
            _build_transcript_data(call_execution)["transcript"],
        ):
            assert "=== TOOL CALLS ===" in transcript
            assert (
                'track_parcel({"tracking_number": "TRK123456"}) -> failed: '
                "HTTP 405: Request failed with status code 405"
            ) in transcript
            assert "open_claim({}) -> ok" in transcript


# ---------------------------------------------------------------------------
# TH-8045 -- sealed verdicts.
# ---------------------------------------------------------------------------

_STORED_VERDICT = {
    "name": "Sealed Eval",
    "output": "Passed",
    "output_type": "Pass/Fail",
    "reason": "the judge said so",
    "status": "completed",
}

_SKIP_REASON = "We could not find enough agent conversation to process this call."
_NO_TRANSCRIPT_REASON = "Call transcript is unavailable, so processing was skipped."


class _NoSkip:
    processing_skipped = False
    processing_skip_reason = ""


class _Skip:
    processing_skipped = True
    processing_skip_reason = _SKIP_REASON


def _seal(call_execution, eval_config):
    """Store a verdict for this config on the call and return a deep copy of it."""
    call_execution.eval_outputs = dict(call_execution.eval_outputs or {})
    call_execution.eval_outputs[str(eval_config.id)] = dict(_STORED_VERDICT)
    call_execution.call_metadata = dict(call_execution.call_metadata or {})
    call_execution.call_metadata["eval_completed"] = True
    call_execution.save(update_fields=["eval_outputs", "call_metadata"])
    return copy.deepcopy(call_execution.eval_outputs[str(eval_config.id)])


def _no_tool_eval(run_test):
    run_test.enable_tool_evaluation = False
    run_test.save(update_fields=["enable_tool_evaluation"])


def _graded_config_ids(mock_single):
    """The eval configs handed to the judge, as a set of ids."""
    return {call.args[0].id for call in mock_single.call_args_list}


def _skipped_payload(eval_config, reason):
    """The exact payload simulate/utils/processing_outcomes.py writes."""
    return {
        "output": None,
        "reason": reason,
        "output_type": None,
        "name": eval_config.name,
        "status": "skipped",
        "skipped": True,
    }


@pytest.mark.django_db
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
@patch("simulate.services.test_executor.decide_processing_skip", lambda **_: _NoSkip)
@patch.object(TestExecutor, "_get_call_transcript_data")
@patch.object(TestExecutor, "_run_single_simulate_evaluation")
def test_task_skip_existing_honours_config_id(
    mock_single,
    mock_transcript,
    run_test,
    call_execution,
    transcript_data,
    eval_template,
):
    """skip-existing on: the sealed config is not graded and not rewritten;
    a sibling config with no verdict still is."""
    _no_tool_eval(run_test)
    mock_transcript.return_value = transcript_data
    sealed = _make_eval({"conversation": "call.transcript"}, run_test, eval_template)
    fresh = _make_eval({"conversation": "call.transcript"}, run_test, eval_template)
    before = _seal(call_execution, sealed)

    TestExecutor()._run_simulate_evaluations(call_execution, skip_existing=True)

    assert _graded_config_ids(mock_single) == {fresh.id}
    call_execution.refresh_from_db()
    assert call_execution.eval_outputs[str(sealed.id)] == before


_HAS_STORED_VERDICT_CFG_ID = "abc12300-0000-0000-0000-000000000000"


@pytest.mark.parametrize(
    "eval_outputs, expected",
    [
        pytest.param(
            {_HAS_STORED_VERDICT_CFG_ID: {"status": "completed", "output": "Passed"}},
            True,
            id="completed_row_seals",
        ),
        pytest.param(
            {
                _HAS_STORED_VERDICT_CFG_ID: {
                    "status": StatusType.COMPLETED.value,
                    "output": "Passed",
                }
            },
            True,
            id="completed_row_seals_real_status_type_value",
        ),
        pytest.param(
            {_HAS_STORED_VERDICT_CFG_ID: {"status": "pending"}},
            False,
            id="pending_placeholder_does_not_seal",
        ),
        pytest.param(
            {
                _HAS_STORED_VERDICT_CFG_ID: {
                    "status": "skipped",
                    "skipped": True,
                    "output": None,
                }
            },
            False,
            id="skipped_payload_does_not_seal",
        ),
        pytest.param(
            {_HAS_STORED_VERDICT_CFG_ID: {"status": StatusType.FAILED.value}},
            False,
            id="failed_row_does_not_seal",
        ),
        pytest.param(
            {_HAS_STORED_VERDICT_CFG_ID: {}},
            False,
            id="empty_dict_row_does_not_seal",
        ),
        pytest.param(
            {_HAS_STORED_VERDICT_CFG_ID: None},
            False,
            id="none_row_does_not_seal",
        ),
        pytest.param({}, False, id="missing_config_key_does_not_seal"),
        pytest.param(None, False, id="eval_outputs_itself_none_does_not_seal"),
        pytest.param(
            {_HAS_STORED_VERDICT_CFG_ID: {"output": "Passed"}},
            True,
            id="status_less_non_empty_row_seals_conservative_form",
        ),
        pytest.param(
            {
                _HAS_STORED_VERDICT_CFG_ID: {
                    "reason": "Column mapping mismatch: ...",
                    "error": "error",
                    "name": "x",
                    "timestamp": "2026-09-23T00:00:00+00:00",
                    "output": None,
                    "output_type": "score",
                    "status": StatusType.FAILED.value,
                }
            },
            False,
            id="xl_shaped_errored_row_with_status_does_not_seal",
        ),
        pytest.param(
            {
                _HAS_STORED_VERDICT_CFG_ID: {
                    "reason": "Evaluation failed. Please contact Future AGI support.",
                    "error": "error",
                    "name": "x",
                    "timestamp": "2026-09-23T00:00:00+00:00",
                    "output": None,
                    "output_type": "score",
                }
            },
            True,
            id="legacy_status_less_errored_row_seals",
        ),
        # The isinstance(row, dict) guard exists to make a truthy non-dict
        # row not crash; these pin what it returns for those shapes -- a
        # non-dict row can never carry a "status" key, so it always seals
        # when truthy.
        pytest.param(
            {_HAS_STORED_VERDICT_CFG_ID: "Passed"},
            True,
            id="non_dict_str_row_seals",
        ),
        pytest.param(
            {_HAS_STORED_VERDICT_CFG_ID: ["x"]},
            True,
            id="non_dict_list_row_seals",
        ),
        pytest.param(
            {_HAS_STORED_VERDICT_CFG_ID: 1},
            True,
            id="non_dict_int_row_seals",
        ),
        pytest.param(
            {_HAS_STORED_VERDICT_CFG_ID: {"status": 123}},
            True,
            id="dict_with_non_string_status_seals",
        ),
    ],
)
def test_has_stored_verdict_edge_shapes(eval_outputs, expected):
    """``has_stored_verdict`` returns False only for a pending placeholder, a
    skipped payload, or a ``Failed`` grading -- any other non-empty row
    seals, including a status-less one. Also covers a legacy status-less
    errored/no-transcript row (still seals, indistinguishable from a real
    completed row) and a truthy non-dict row (always seals, since it can
    never carry a "status" key)."""
    call_execution = SimpleNamespace(eval_outputs=eval_outputs)

    assert has_stored_verdict(call_execution, _HAS_STORED_VERDICT_CFG_ID) is expected


@pytest.mark.django_db
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
@patch("simulate.services.test_executor.decide_processing_skip", lambda **_: _NoSkip)
@patch.object(TestExecutor, "_get_call_transcript_data")
@patch.object(TestExecutor, "_run_single_simulate_evaluation")
def test_a_pending_placeholder_row_does_not_seal(
    mock_single,
    mock_transcript,
    run_test,
    call_execution,
    transcript_data,
    eval_template,
):
    """A ``{"status": "pending"}`` placeholder is written by the bulk rerun
    paths before grading starts (not a verdict), so it does not seal under
    skip-existing: the pending config is graded like a fresh one, and grading
    replaces its row with the real verdict.

    The final assertion checks ``call_metadata["eval_completed"]`` rather
    than only re-comparing ``eval_outputs`` to the mock's own write: that
    flag is set by ``_check_and_update_eval_completion``, which re-reads
    ``eval_outputs`` from the database, so this proves the production
    completion check itself saw the row as no longer pending."""
    _no_tool_eval(run_test)
    mock_transcript.return_value = transcript_data
    pending_config = _make_eval(
        {"conversation": "call.transcript"}, run_test, eval_template
    )
    call_execution.eval_outputs = {str(pending_config.id): {"status": "pending"}}
    call_execution.save(update_fields=["eval_outputs"])

    def _grade(eval_config, call_exec, _transcript_data):
        call_exec.eval_outputs = dict(call_exec.eval_outputs or {})
        call_exec.eval_outputs[str(eval_config.id)] = dict(_STORED_VERDICT)
        call_exec.save(update_fields=["eval_outputs"])

    mock_single.side_effect = _grade

    TestExecutor()._run_simulate_evaluations(call_execution, skip_existing=True)

    assert pending_config.id in _graded_config_ids(mock_single)
    call_execution.refresh_from_db()
    assert call_execution.eval_outputs[str(pending_config.id)] == _STORED_VERDICT
    assert call_execution.call_metadata["eval_completed"] is True


@pytest.mark.django_db
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
@patch("simulate.services.test_executor.decide_processing_skip", lambda **_: _NoSkip)
@patch.object(TestExecutor, "_get_call_transcript_data")
@patch.object(TestExecutor, "_run_single_simulate_evaluation")
def test_a_skipped_payload_row_does_not_seal(
    mock_single,
    mock_transcript,
    run_test,
    call_execution,
    transcript_data,
    eval_template,
):
    """A stored skipped payload (``build_skipped_eval_output_payload``'s
    shape, ``status`` ``"skipped"``) is not a verdict -- it is what the
    "conversation too short" / "no transcript" branches write before the
    per-eval loop, for a call whose inputs can change later. So the config
    is graded exactly like a fresh one."""
    _no_tool_eval(run_test)
    mock_transcript.return_value = transcript_data
    skipped_config = _make_eval(
        {"conversation": "call.transcript"}, run_test, eval_template
    )
    call_execution.eval_outputs = {
        str(skipped_config.id): _skipped_payload(skipped_config, _SKIP_REASON)
    }
    call_execution.save(update_fields=["eval_outputs"])

    TestExecutor()._run_simulate_evaluations(call_execution, skip_existing=True)

    assert skipped_config.id in _graded_config_ids(mock_single)


@pytest.mark.django_db
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
@patch("simulate.services.test_executor.decide_processing_skip", lambda **_: _NoSkip)
@patch.object(TestExecutor, "_get_call_transcript_data")
@patch.object(TestExecutor, "_run_single_simulate_evaluation")
def test_an_errored_grading_row_does_not_seal(
    mock_single,
    mock_transcript,
    run_test,
    call_execution,
    transcript_data,
    eval_template,
):
    """An errored grading row (``status`` ``StatusType.FAILED.value``, the
    shape ``_run_single_simulate_evaluation``'s ``except`` branch writes) is
    not a verdict either -- a judge outage during a run-level add must not
    permanently seal the call for this config."""
    _no_tool_eval(run_test)
    mock_transcript.return_value = transcript_data
    errored_config = _make_eval(
        {"conversation": "call.transcript"}, run_test, eval_template
    )
    call_execution.eval_outputs = {
        str(errored_config.id): {
            "reason": "Evaluation failed. Please contact Future AGI support.",
            "error": "error",
            "name": errored_config.name,
            "timestamp": "2026-09-23T00:00:00+00:00",
            "output": None,
            "output_type": None,
            "status": StatusType.FAILED.value,
        }
    }
    call_execution.save(update_fields=["eval_outputs"])

    TestExecutor()._run_simulate_evaluations(call_execution, skip_existing=True)

    assert errored_config.id in _graded_config_ids(mock_single)


@pytest.mark.django_db
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
@patch("simulate.services.test_executor.decide_processing_skip", lambda **_: _NoSkip)
@patch.object(TestExecutor, "_get_call_transcript_data")
@patch.object(TestExecutor, "_run_single_simulate_evaluation")
def test_skip_existing_off_still_regrades_a_stored_verdict(
    mock_single,
    mock_transcript,
    run_test,
    call_execution,
    transcript_data,
    eval_template,
):
    """skip-existing off is exactly today's behaviour -- the receipt path and
    the eval-only re-run keep overwriting. Documented on purpose so nobody
    "fixes" it silently."""
    _no_tool_eval(run_test)
    mock_transcript.return_value = transcript_data
    sealed = _make_eval({"conversation": "call.transcript"}, run_test, eval_template)
    _seal(call_execution, sealed)

    TestExecutor()._run_simulate_evaluations(call_execution, skip_existing=False)

    assert sealed.id in _graded_config_ids(mock_single)


@pytest.mark.django_db
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
@patch("simulate.services.test_executor.decide_processing_skip", lambda **_: _Skip)
@patch.object(TestExecutor, "_run_single_simulate_evaluation")
def test_skipped_branch_never_replaces_a_real_verdict(
    mock_single,
    run_test,
    call_execution,
    eval_template,
):
    """ "Conversation too short" with skip-existing on: the sealed config
    keeps its verdict byte-for-byte, a config with no verdict gets the
    skipped payload."""
    _no_tool_eval(run_test)
    sealed = _make_eval({"conversation": "call.transcript"}, run_test, eval_template)
    empty = _make_eval({"conversation": "call.transcript"}, run_test, eval_template)
    before = _seal(call_execution, sealed)

    TestExecutor()._run_simulate_evaluations(call_execution, skip_existing=True)

    call_execution.refresh_from_db()
    assert call_execution.eval_outputs[str(sealed.id)] == before
    assert call_execution.eval_outputs[str(empty.id)] == _skipped_payload(
        empty, _SKIP_REASON
    )
    mock_single.assert_not_called()
    assert call_execution.call_metadata["processing_skipped"] is True
    assert call_execution.call_metadata["eval_completed"] is True


@pytest.mark.django_db
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
@patch("simulate.services.test_executor.decide_processing_skip", lambda **_: _Skip)
@patch.object(TestExecutor, "_run_single_simulate_evaluation")
def test_skipped_branch_overwrites_when_skip_existing_is_off(
    mock_single,
    run_test,
    call_execution,
    eval_template,
):
    """With the flag off the skipped payload still lands on every config --
    today's behaviour, unchanged."""
    _no_tool_eval(run_test)
    sealed = _make_eval({"conversation": "call.transcript"}, run_test, eval_template)
    _seal(call_execution, sealed)

    TestExecutor()._run_simulate_evaluations(call_execution, skip_existing=False)

    call_execution.refresh_from_db()
    assert call_execution.eval_outputs[str(sealed.id)] == _skipped_payload(
        sealed, _SKIP_REASON
    )


@pytest.mark.django_db
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
@patch("simulate.services.test_executor.decide_processing_skip", lambda **_: _NoSkip)
@patch.object(TestExecutor, "_get_call_transcript_data")
@patch.object(TestExecutor, "_run_single_simulate_evaluation")
def test_no_transcript_branch_never_replaces_a_real_verdict(
    mock_single,
    mock_transcript,
    run_test,
    call_execution,
    transcript_data,
    eval_template,
):
    """The "no transcript" branch routes through the same helper, so it is
    guarded too -- it swallows any read error into an empty transcript."""
    _no_tool_eval(run_test)
    mock_transcript.return_value = {**transcript_data, "transcript": ""}
    sealed = _make_eval({"conversation": "call.transcript"}, run_test, eval_template)
    empty = _make_eval({"conversation": "call.transcript"}, run_test, eval_template)
    before = _seal(call_execution, sealed)

    TestExecutor()._run_simulate_evaluations(call_execution, skip_existing=True)

    call_execution.refresh_from_db()
    assert call_execution.eval_outputs[str(sealed.id)] == before
    assert call_execution.eval_outputs[str(empty.id)] == _skipped_payload(
        empty, _NO_TRANSCRIPT_REASON
    )
    mock_single.assert_not_called()


# ---------------------------------------------------------------------------
# xl.py's standalone (Temporal) evaluation orchestrator mirrors the same
# skip-existing guards as TestExecutor._run_simulate_evaluations.
# ---------------------------------------------------------------------------


def _xl_graded_config_ids(mock_single):
    """The eval configs handed to the judge via xl.py's ``_run_single_evaluation``."""
    return {call.args[0].id for call in mock_single.call_args_list}


@pytest.mark.django_db
@patch("simulate.temporal.activities.xl.close_old_connections", lambda: None)
@patch("simulate.temporal.activities.xl._build_transcript_data")
@patch("simulate.temporal.activities.xl._run_single_evaluation")
def test_xl_standalone_honours_skip_existing(
    mock_single,
    mock_transcript,
    run_test,
    call_execution,
    transcript_data,
    eval_template,
):
    """skip-existing on: the sealed config is not re-graded by xl.py's
    standalone orchestrator and its row is not rewritten; a sibling config
    with no verdict still is graded."""
    from simulate.temporal.activities.xl import _run_evaluations_standalone

    _no_tool_eval(run_test)
    mock_transcript.return_value = transcript_data
    sealed = _make_eval({"conversation": "call.transcript"}, run_test, eval_template)
    fresh = _make_eval({"conversation": "call.transcript"}, run_test, eval_template)
    before = _seal(call_execution, sealed)

    _run_evaluations_standalone(call_execution, skip_existing=True)

    assert _xl_graded_config_ids(mock_single) == {fresh.id}
    call_execution.refresh_from_db()
    assert call_execution.eval_outputs[str(sealed.id)] == before


@pytest.mark.django_db
@patch("simulate.temporal.activities.xl.close_old_connections", lambda: None)
@patch("simulate.temporal.activities.xl._build_transcript_data")
@patch("simulate.temporal.activities.xl._run_single_evaluation")
def test_xl_standalone_skip_existing_off_still_regrades_a_stored_verdict(
    mock_single,
    mock_transcript,
    run_test,
    call_execution,
    transcript_data,
    eval_template,
):
    """skip-existing off is exactly today's behaviour on the xl.py path too --
    every config in the batch is (re)graded."""
    from simulate.temporal.activities.xl import _run_evaluations_standalone

    _no_tool_eval(run_test)
    mock_transcript.return_value = transcript_data
    sealed = _make_eval({"conversation": "call.transcript"}, run_test, eval_template)
    _seal(call_execution, sealed)

    _run_evaluations_standalone(call_execution, skip_existing=False)

    assert sealed.id in _xl_graded_config_ids(mock_single)


@pytest.mark.django_db
@patch("simulate.temporal.activities.xl.close_old_connections", lambda: None)
@patch("simulate.temporal.activities.xl._build_transcript_data")
@patch("simulate.temporal.activities.xl._run_single_evaluation")
def test_xl_standalone_no_transcript_branch_never_replaces_a_real_verdict(
    mock_single,
    mock_transcript,
    run_test,
    call_execution,
    transcript_data,
    eval_template,
):
    """The "no transcript" branch is reachable in isolation on the xl.py path
    (it does not route through a shared helper, so it needed its own guard)
    -- with skip-existing on, the sealed config keeps its verdict
    byte-for-byte and a config with no verdict gets the "no transcript"
    payload, in ``build_skipped_eval_output_payload``'s shape except for
    ``output_type``, which this write restores to the derived KPI type
    instead of the builder's ``None`` (see
    ``test_xl_standalone_no_transcript_write_keeps_derived_output_type``)."""
    from simulate.temporal.activities.xl import _run_evaluations_standalone

    _no_tool_eval(run_test)
    mock_transcript.return_value = {**transcript_data, "transcript": ""}
    sealed = _make_eval({"conversation": "call.transcript"}, run_test, eval_template)
    empty = _make_eval({"conversation": "call.transcript"}, run_test, eval_template)
    before = _seal(call_execution, sealed)

    _run_evaluations_standalone(call_execution, skip_existing=True)

    call_execution.refresh_from_db()
    assert call_execution.eval_outputs[str(sealed.id)] == before
    expected_empty = _skipped_payload(empty, "No transcript data available")
    expected_empty["output_type"] = derive_kpi_output_type(eval_template)
    assert call_execution.eval_outputs[str(empty.id)] == expected_empty
    mock_single.assert_not_called()


@pytest.mark.django_db
@patch("simulate.temporal.activities.xl.close_old_connections", lambda: None)
@patch("simulate.temporal.activities.xl._build_transcript_data")
@patch("simulate.temporal.activities.xl._run_single_evaluation")
def test_xl_standalone_no_transcript_write_keeps_derived_output_type(
    mock_single,
    mock_transcript,
    run_test,
    call_execution,
    transcript_data,
    eval_template,
):
    """The no-transcript write in ``_run_evaluations_standalone`` switched to
    ``build_skipped_eval_output_payload``, but that builder always sets
    ``output_type`` to ``None``. The write restores it to the template's
    derived type (``derive_kpi_output_type``) on top of the skipped-payload
    shape, as the other eval writers stamp their rows."""
    from simulate.temporal.activities.xl import _run_evaluations_standalone

    _no_tool_eval(run_test)
    mock_transcript.return_value = {**transcript_data, "transcript": ""}
    config = _make_eval({"conversation": "call.transcript"}, run_test, eval_template)

    _run_evaluations_standalone(call_execution, skip_existing=True)

    call_execution.refresh_from_db()
    row = call_execution.eval_outputs[str(config.id)]
    assert row["status"] == "skipped"
    assert row["skipped"] is True
    assert row["output_type"] == derive_kpi_output_type(eval_template)
    mock_single.assert_not_called()


@pytest.mark.django_db
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
@patch("simulate.services.test_executor.decide_processing_skip", lambda **_: _NoSkip)
@patch.object(TestExecutor, "_get_call_transcript_data")
@patch.object(TestExecutor, "_run_single_simulate_evaluation")
def test_task_an_xl_shaped_errored_row_with_status_does_not_seal(
    mock_single,
    mock_transcript,
    run_test,
    call_execution,
    transcript_data,
    eval_template,
):
    """The exact row shape ``xl.py::_run_single_evaluation`` now writes on an
    error (``status`` ``StatusType.FAILED.value``) does not seal on the
    ``TestExecutor`` loop either -- the two write paths must agree, since
    both go through the same predicate."""
    _no_tool_eval(run_test)
    mock_transcript.return_value = transcript_data
    errored_config = _make_eval(
        {"conversation": "call.transcript"}, run_test, eval_template
    )
    call_execution.eval_outputs = {
        str(errored_config.id): {
            "reason": "Evaluation failed. Please contact Future AGI support.",
            "error": "error",
            "name": errored_config.name,
            "timestamp": "2026-09-23T00:00:00+00:00",
            "output": None,
            "output_type": None,
            "status": StatusType.FAILED.value,
        }
    }
    call_execution.save(update_fields=["eval_outputs"])

    TestExecutor()._run_simulate_evaluations(call_execution, skip_existing=True)

    assert errored_config.id in _graded_config_ids(mock_single)


@pytest.mark.django_db
@patch("simulate.temporal.activities.xl.close_old_connections", lambda: None)
@patch("simulate.temporal.activities.xl._build_transcript_data")
@patch("simulate.temporal.activities.xl._run_single_evaluation")
def test_xl_standalone_an_errored_grading_row_does_not_seal(
    mock_single,
    mock_transcript,
    run_test,
    call_execution,
    transcript_data,
    eval_template,
):
    """An errored grading row as ``xl.py::_run_single_evaluation`` now writes
    it (``status`` ``StatusType.FAILED.value``) is not a verdict on the
    standalone/Temporal path either: a judge outage during a run-level add
    must not permanently seal the call for this config."""
    from simulate.temporal.activities.xl import _run_evaluations_standalone

    _no_tool_eval(run_test)
    mock_transcript.return_value = transcript_data
    errored_config = _make_eval(
        {"conversation": "call.transcript"}, run_test, eval_template
    )
    call_execution.eval_outputs = {
        str(errored_config.id): {
            "reason": "Evaluation failed. Please contact Future AGI support.",
            "error": "error",
            "name": errored_config.name,
            "timestamp": "2026-09-23T00:00:00+00:00",
            "output": None,
            "output_type": None,
            "status": StatusType.FAILED.value,
        }
    }
    call_execution.save(update_fields=["eval_outputs"])

    _run_evaluations_standalone(call_execution, skip_existing=True)

    assert errored_config.id in _xl_graded_config_ids(mock_single)


@pytest.mark.django_db
@patch("simulate.temporal.activities.xl.close_old_connections", lambda: None)
@patch("simulate.temporal.activities.xl._build_transcript_data")
@patch("simulate.temporal.activities.xl._run_single_evaluation")
def test_xl_standalone_legacy_status_less_errored_row_seals(
    mock_single,
    mock_transcript,
    run_test,
    call_execution,
    transcript_data,
    eval_template,
):
    """A row written by the code as it stood before this fix -- an errored
    grading with no ``status`` key at all -- is indistinguishable from any
    other status-less completed row, so it still seals. It is treated as a
    verdict and is not re-graded even with ``skip_existing`` on; the
    eval-only re-run (which wipes ``eval_outputs`` wholesale) is the only
    way to clear it. This is the intended, documented consequence of the
    conservative predicate form, not a bug."""
    from simulate.temporal.activities.xl import _run_evaluations_standalone

    _no_tool_eval(run_test)
    mock_transcript.return_value = transcript_data
    legacy_errored_config = _make_eval(
        {"conversation": "call.transcript"}, run_test, eval_template
    )
    legacy_row = {
        "reason": "Evaluation failed. Please contact Future AGI support.",
        "error": "error",
        "name": legacy_errored_config.name,
        "timestamp": "2026-09-23T00:00:00+00:00",
        "output": None,
        "output_type": None,
    }
    call_execution.eval_outputs = {str(legacy_errored_config.id): dict(legacy_row)}
    call_execution.save(update_fields=["eval_outputs"])

    _run_evaluations_standalone(call_execution, skip_existing=True)

    assert legacy_errored_config.id not in _xl_graded_config_ids(mock_single)
    call_execution.refresh_from_db()
    assert call_execution.eval_outputs[str(legacy_errored_config.id)] == legacy_row


def test_task_signature_supports_the_run_level_add_kwargs():
    """The task's call id is bound positionally, so ``call_execution_id``
    being the first parameter is load-bearing. Pins that the three names
    exist with the right defaults -- not the whole parameter list, so an
    unrelated new keyword-only parameter doesn't fail this test -- and binds
    through the real signature to assert the id lands on
    ``call_execution_id``, since a membership-only check would stay green
    even if the parameters were reordered and the call id silently bound to
    the wrong name."""
    params = inspect.signature(_run_simulate_evaluations_task).parameters
    assert "call_execution_id" in params
    assert "eval_config_ids" in params
    assert "skip_existing" in params
    assert params["eval_config_ids"].default is None
    assert params["skip_existing"].default is False

    bound = inspect.signature(_run_simulate_evaluations_task).bind(
        "cid", eval_config_ids=["x"], skip_existing=True
    )
    assert bound.arguments["call_execution_id"] == "cid"


@pytest.mark.django_db
def test_receipt_dispatch_binds_skip_existing_false(
    run_test, call_execution, eval_template
):
    """The receipt path regrades, on purpose: whatever shape it calls
    ``apply_async`` with, the effective ``skip_existing`` the task receives is
    False. Bound through the real signature rather than a pinned call shape,
    so a behaviour-identical refactor of the dispatch call (e.g. moving the
    positional args into kwargs) does not fail this test. Documenting today's
    behaviour so nobody "fixes" it silently."""
    from simulate.services.alk_simulate_ingestion import _dispatch_evaluations_once

    config = _make_eval({"conversation": "call.transcript"}, run_test, eval_template)
    call_execution.call_metadata = {}
    call_execution.save(update_fields=["call_metadata"])

    with patch(
        "simulate.services.test_executor._run_simulate_evaluations_task.apply_async"
    ) as spy:
        assert (
            _dispatch_evaluations_once(call_execution, eval_config_ids=[str(config.id)])
            is True
        )

    call_args = spy.call_args
    task_args = call_args.kwargs.get("args", call_args.args)
    task_kwargs = call_args.kwargs.get("kwargs", {})
    bound = inspect.signature(_run_simulate_evaluations_task).bind(
        *task_args, **task_kwargs
    )
    bound.apply_defaults()
    assert bound.arguments["call_execution_id"] == str(call_execution.id)
    assert bound.arguments["eval_config_ids"] == [str(config.id)]
    assert bound.arguments.get("skip_existing", False) is False


@pytest.mark.django_db
class TestToolEvaluationGate:
    """The tool-call judge, as a harness environment actually reaches it.

    No LLM is called: `ToolEvalAgent` is patched at its import site in
    `test_executor` in every case but one --
    `test_harness_tool_call_is_extracted_with_its_result`, which drives
    `ToolEvalAgent`'s private helpers directly and builds the real class
    with `llm=Mock()` instead.
    """

    def _chat_agent(self, agent_definition):
        agent_definition.agent_type = AgentDefinition.AgentTypeChoices.TEXT
        agent_definition.save(update_fields=["agent_type"])
        return agent_definition

    def test_the_switch_is_what_decides(
        self, test_execution, chat_call_execution, agent_definition
    ):
        """The judge is never constructed while the switch is off, and is while it is on."""
        self._chat_agent(agent_definition)
        test_execution.run_test.enable_tool_evaluation = False
        test_execution.run_test.save(update_fields=["enable_tool_evaluation"])

        with patch("simulate.services.test_executor.ToolEvalAgent") as judge:
            TestExecutor()._run_tool_evaluation(chat_call_execution, test_execution)
        judge.assert_not_called()

        test_execution.run_test.enable_tool_evaluation = True
        test_execution.run_test.save(update_fields=["enable_tool_evaluation"])

        with patch("simulate.services.test_executor.ToolEvalAgent") as judge:
            judge.return_value._get_chat_data_from_database.return_value = {
                "conversation_context": [],
                "messages": [],
            }
            judge.return_value._extract_tool_calls.return_value = []
            TestExecutor()._run_tool_evaluation(chat_call_execution, test_execution)
        judge.assert_called_once_with()

    def test_a_harness_chat_call_clears_the_call_type_gate(
        self, test_execution, chat_call_execution, agent_definition
    ):
        """A harness chat call has no `service_provider_call_id`, and
        `_run_tool_evaluation`'s call-type guard still lets it through
        because its `simulation_call_type` is TEXT."""
        self._chat_agent(agent_definition)
        test_execution.run_test.enable_tool_evaluation = True
        test_execution.run_test.save(update_fields=["enable_tool_evaluation"])
        assert (
            chat_call_execution.simulation_call_type
            == CallExecution.SimulationCallType.TEXT
        )
        assert not chat_call_execution.service_provider_call_id

        with patch("simulate.services.test_executor.ToolEvalAgent") as judge:
            judge.return_value._get_chat_data_from_database.return_value = {
                "conversation_context": [],
                "messages": [],
            }
            judge.return_value._extract_tool_calls.return_value = []
            TestExecutor()._run_tool_evaluation(chat_call_execution, test_execution)

        judge.return_value._get_chat_data_from_database.assert_called_once_with(
            chat_call_execution
        )
        # With no tool calls the method records that it looked, and writes
        # nothing to `tool_outputs`.
        chat_call_execution.refresh_from_db()
        assert chat_call_execution.evaluation_data["tool_column_order"] == []
        assert not chat_call_execution.tool_outputs

    def test_an_agent_definition_with_no_version_still_reaches_the_judge(
        self, test_execution, chat_call_execution, agent_definition, agent_version
    ):
        """The harness shape -- an AgentDefinition provisioned without any
        AgentVersion, and a TestExecution carrying none either -- still
        reaches the judge instead of crashing on `agent_version.configuration_snapshot`.
        """
        self._chat_agent(agent_definition)
        test_execution.run_test.enable_tool_evaluation = True
        test_execution.run_test.save(update_fields=["enable_tool_evaluation"])
        test_execution.agent_version = None
        test_execution.save(update_fields=["agent_version"])
        agent_version.delete()
        assert agent_definition.latest_version is None

        with patch("simulate.services.test_executor.ToolEvalAgent") as judge:
            judge.return_value._get_chat_data_from_database.return_value = {
                "conversation_context": [],
                "messages": [],
            }
            judge.return_value._extract_tool_calls.return_value = []
            TestExecutor()._run_tool_evaluation(chat_call_execution, test_execution)

        judge.return_value._get_chat_data_from_database.assert_called_once_with(
            chat_call_execution
        )

    @patch("simulate.services.test_executor.close_old_connections", lambda: None)
    def test_tool_judge_runs_when_the_switch_is_on_and_no_eval_configs_exist(
        self, test_execution, chat_call_execution
    ):
        """The switch is independent of the eval catalogue -- an explicit
        (harness) dispatch with zero `SimulateEvalConfig` rows must still
        reach the judge when the switch is on."""
        test_execution.run_test.enable_tool_evaluation = True
        test_execution.run_test.save(update_fields=["enable_tool_evaluation"])

        with patch.object(TestExecutor, "_run_tool_evaluation") as spy:
            TestExecutor()._run_simulate_evaluations(
                chat_call_execution, eval_config_ids=[]
            )

        assert spy.call_count == 1

    @patch("simulate.services.test_executor.close_old_connections", lambda: None)
    def test_an_explicitly_empty_selection_grades_nothing(
        self, test_execution, chat_call_execution, run_test, eval_template
    ):
        """`[]` means "grade nothing from the catalogue", never "grade every
        config on the run test" -- which would re-grade a harness result
        column's stored verdict."""
        _make_eval({}, run_test, eval_template)  # the harness result-column shape
        test_execution.run_test.enable_tool_evaluation = True
        test_execution.run_test.save(update_fields=["enable_tool_evaluation"])
        with (
            patch.object(TestExecutor, "_run_single_simulate_evaluation") as graded,
            patch.object(TestExecutor, "_run_tool_evaluation") as judge,
        ):
            TestExecutor()._run_simulate_evaluations(
                chat_call_execution, eval_config_ids=[]
            )
        graded.assert_not_called()
        assert judge.call_count == 1

    def test_a_crash_before_the_config_check_still_stamps_completion_on_an_empty_selection(
        self, test_execution, chat_call_execution, run_test, eval_template
    ):
        """A crash before the main "eval configs" check still passes the
        original `eval_config_ids=[]` through unchanged, so an explicit
        empty selection stamps `eval_completed=True` immediately even though
        `run_test` carries a live `SimulateEvalConfig` that was never graded."""
        _make_eval({}, run_test, eval_template)
        test_execution.run_test.enable_tool_evaluation = True
        test_execution.run_test.save(update_fields=["enable_tool_evaluation"])

        with patch(
            "simulate.services.test_executor.close_old_connections",
            side_effect=RuntimeError("boom"),
        ):
            TestExecutor()._run_simulate_evaluations(
                chat_call_execution, eval_config_ids=[]
            )

        chat_call_execution.refresh_from_db()
        assert chat_call_execution.call_metadata.get("eval_completed") is True

    @patch("simulate.services.test_executor.close_old_connections", lambda: None)
    def test_a_short_call_with_no_configs_is_tool_graded_on_the_explicit_dispatch_arm(
        self, test_execution, chat_call_execution, run_test, eval_template
    ):
        """A too-short call on the explicit (harness) dispatch arm with zero
        `SimulateEvalConfig` rows still reaches the judge, because that arm
        sits above `decide_processing_skip` and the empty-transcript check."""
        test_execution.run_test.enable_tool_evaluation = True
        test_execution.run_test.save(update_fields=["enable_tool_evaluation"])
        chat_call_execution.duration_seconds = 1
        chat_call_execution.save(update_fields=["duration_seconds"])

        with patch.object(TestExecutor, "_run_tool_evaluation") as spy:
            TestExecutor()._run_simulate_evaluations(
                chat_call_execution, eval_config_ids=[]
            )

        assert spy.call_count == 1

        # Negative companion: the same too-short call, with one live config
        # selected instead of zero, is skipped by `decide_processing_skip`
        # before the judge -- only the zero-config arm sits ahead of it.
        eval_config = _make_eval({}, run_test, eval_template)
        with patch.object(TestExecutor, "_run_tool_evaluation") as spy:
            TestExecutor()._run_simulate_evaluations(
                chat_call_execution, eval_config_ids=[str(eval_config.id)]
            )

        assert spy.call_count == 0

    @patch("simulate.services.test_executor.close_old_connections", lambda: None)
    def test_a_native_run_with_no_configs_and_the_switch_on_does_not_reach_the_judge(
        self, test_execution, chat_call_execution
    ):
        """The "no eval configs" arm only reaches the judge for an explicit
        (harness) dispatch. A native run test's undispatched call
        (`eval_config_ids is None`) does not, by itself, start billing a
        judge per tool call just because the switch is on."""
        test_execution.run_test.enable_tool_evaluation = True
        test_execution.run_test.save(update_fields=["enable_tool_evaluation"])

        with patch.object(TestExecutor, "_run_tool_evaluation") as spy:
            TestExecutor()._run_simulate_evaluations(chat_call_execution)

        assert spy.call_count == 0

    def test_versionless_voice_call_skips_without_calling_the_provider(
        self, test_execution, call_execution, agent_definition, agent_version
    ):
        """A harness voice AgentDefinition provisioned without an
        AgentVersion must skip cleanly, not turn a crash into a wasted
        provider call."""
        test_execution.run_test.enable_tool_evaluation = True
        test_execution.run_test.save(update_fields=["enable_tool_evaluation"])
        test_execution.agent_version = None
        test_execution.save(update_fields=["agent_version"])
        agent_version.delete()
        assert agent_definition.latest_version is None

        call_execution.service_provider_call_id = "vapi-call-1"
        call_execution.tool_outputs = None
        call_execution.save(update_fields=["service_provider_call_id", "tool_outputs"])

        executor = TestExecutor()
        executor.voice_service_manager = Mock()
        with patch("simulate.services.test_executor.ToolEvalAgent"):
            executor._run_tool_evaluation(call_execution, test_execution)

        assert executor.voice_service_manager.get_call.call_count == 0
        call_execution.refresh_from_db()
        assert not call_execution.tool_outputs

    @pytest.mark.requires_ee
    def test_harness_tool_call_is_extracted_with_its_result(self, chat_call_execution):
        """A harness chat call's tool result reaches the judge: ALK writes it as
        `kind=tool_call_result` on a `role=assistant` item with no
        `tool_call_id`, and it answers the tool call before it."""
        from ee.agenthub.tool_eval_agent.tool_eval_agent import ToolEvalAgent
        from simulate.models.chat_message import ChatMessageModel

        ChatMessageModel.objects.create(
            call_execution=chat_call_execution,
            role=ChatMessageModel.RoleChoices.ASSISTANT,
            messages=["", "The order shipped yesterday."],
            content=[
                {
                    "role": "assistant",
                    "content": "",
                    "kind": "tool_calls",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "function": {
                                "name": "lookup_order",
                                "arguments": '{"order_id": "123"}',
                            },
                        }
                    ],
                },
                {
                    "role": "assistant",
                    "content": "The order shipped yesterday.",
                    "kind": "tool_call_result",
                },
            ],
            session_id="alk-chat-test",
            organization=chat_call_execution.test_execution.run_test.organization,
            workspace=chat_call_execution.test_execution.run_test.workspace,
        )

        agent = ToolEvalAgent(llm=Mock())
        call_data = agent._get_chat_data_from_database(chat_call_execution)
        tool_calls = agent._extract_tool_calls(call_data)

        assert len(tool_calls) == 1
        assert tool_calls[0]["tool_call_id"] == "call_1"
        assert tool_calls[0]["tool_name"] == "lookup_order"
        assert tool_calls[0]["arguments"] == {"order_id": "123"}
        assert tool_calls[0]["result"] == "The order shipped yesterday."
        # The tool's output is not read back as something the agent said.
        speech = [
            item["content"]
            for item in call_data["conversation_context"]
            if item["speaker_role"] != "tool_call_result"
        ]
        assert "The order shipped yesterday." not in speech

    def _ingest_harness_chat(self, call_execution):
        """Store a two-tool harness transcript through ingestion itself: flat
        `{id, name, arguments}` tool calls and id-less results, in call order."""
        from simulate.services.alk_simulate_ingestion import (
            _store_alk_chat_messages,
        )

        _store_alk_chat_messages(
            call_execution,
            [
                {"speaker_role": "user", "content": "Where is order 123?"},
                {
                    "speaker_role": "tool_calls",
                    "content": "lookup_order, track_parcel",
                    "tool_calls": [
                        {
                            "id": "c1",
                            "name": "lookup_order",
                            "arguments": {"order_id": "123"},
                        },
                        {
                            "id": "c2",
                            "name": "track_parcel",
                            "arguments": {"order_id": "123"},
                        },
                    ],
                },
                {
                    "speaker_role": "tool_call_result",
                    "content": '{"status": "shipped"}',
                },
                {"speaker_role": "tool_call_result", "content": "Out for delivery"},
                {"speaker_role": "assistant", "content": "It is out for delivery."},
            ],
        )

    @pytest.mark.requires_ee
    def test_ingested_harness_tool_calls_get_their_results_in_call_order(
        self, chat_call_execution
    ):
        from ee.agenthub.tool_eval_agent.tool_eval_agent import ToolEvalAgent

        self._ingest_harness_chat(chat_call_execution)

        agent = ToolEvalAgent(llm=Mock())
        call_data = agent._get_chat_data_from_database(chat_call_execution)
        tool_calls = sorted(
            agent._extract_tool_calls(call_data), key=lambda c: c["tool_call_id"]
        )

        assert [
            (c["tool_call_id"], c["tool_name"], c["arguments"], c["result"])
            for c in tool_calls
        ] == [
            ("c1", "lookup_order", {"order_id": "123"}, {"status": "shipped"}),
            ("c2", "track_parcel", {"order_id": "123"}, "Out for delivery"),
        ]

    @pytest.mark.requires_ee
    def test_the_chat_adapter_pairs_ingested_harness_results_too(
        self, chat_call_execution
    ):
        """The Temporal path reads chats through `ChatToolCallAdapter`."""
        from ee.agenthub.tool_eval_agent.adapters import ChatToolCallAdapter
        from ee.agenthub.tool_eval_agent.tool_eval_agent import ToolEvalAgent

        self._ingest_harness_chat(chat_call_execution)

        messages = ChatToolCallAdapter().get_tool_call_transcript(chat_call_execution)
        assert [
            (m.role, m.tool_call_id, m.content)
            for m in messages
            if m.role in ("tool_call", "tool_call_result")
        ] == [
            ("tool_call", "c1", "lookup_order"),
            ("tool_call", "c2", "track_parcel"),
            ("tool_call_result", "c1", '{"status": "shipped"}'),
            ("tool_call_result", "c2", "Out for delivery"),
        ]
        assert [m.content for m in messages if m.role == "bot"] == [
            "It is out for delivery."
        ]

        data = ToolEvalAgent(llm=Mock()).evaluate_tool_calls(messages)
        assert [
            (c["tool_name"], c["arguments"], c["result"])
            for c in data["tool_calls_data"]
        ] == [
            ("lookup_order", {"order_id": "123"}, {"status": "shipped"}),
            ("track_parcel", {"order_id": "123"}, "Out for delivery"),
        ]

    @pytest.mark.requires_ee
    def test_a_native_tool_result_is_still_matched_by_its_id(self, chat_call_execution):
        from ee.agenthub.tool_eval_agent.tool_eval_agent import ToolEvalAgent
        from simulate.models.chat_message import ChatMessageModel

        ChatMessageModel.objects.create(
            call_execution=chat_call_execution,
            role=ChatMessageModel.RoleChoices.ASSISTANT,
            messages=[""],
            content=[
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": "a", "function": {"name": "one", "arguments": "{}"}},
                        {"id": "b", "function": {"name": "two", "arguments": "{}"}},
                    ],
                },
                {"role": "tool", "tool_call_id": "b", "content": "second"},
                {"role": "tool", "tool_call_id": "a", "content": "first"},
            ],
            session_id="native-chat-test",
            organization=chat_call_execution.test_execution.run_test.organization,
            workspace=chat_call_execution.test_execution.run_test.workspace,
        )

        agent = ToolEvalAgent(llm=Mock())
        tool_calls = agent._extract_tool_calls(
            agent._get_chat_data_from_database(chat_call_execution)
        )
        assert {c["tool_call_id"]: c["result"] for c in tool_calls} == {
            "a": "first",
            "b": "second",
        }

    @pytest.mark.requires_ee
    def test_hosted_chat_reads_recorded_provider_tool_calls_when_chat_rows_have_none(
        self, test_execution, chat_call_execution, agent_definition
    ):
        """Hosted harness text runs store plain text turns in ChatMessageModel and
        project sealed tool_trace rows into provider_call_data['livekit']['tool_calls'].
        Both TestExecutor and ChatToolCallAdapter must extract and grade those calls."""
        from ee.agenthub.tool_eval_agent.adapters import ChatToolCallAdapter
        from ee.agenthub.tool_eval_agent.tool_eval_agent import ToolEvalAgent
        from simulate.services.alk_simulate_ingestion import _store_alk_chat_messages
        from tfc.constants.api_calls import APICallStatusChoices

        self._chat_agent(agent_definition)
        test_execution.run_test.enable_tool_evaluation = True
        test_execution.run_test.save(update_fields=["enable_tool_evaluation"])

        _store_alk_chat_messages(
            chat_call_execution,
            [
                {
                    "speaker_role": "user",
                    "content": "What are your FAQ topics and shipping_time policy?",
                    "start_time_ms": 4500,
                },
                {
                    "speaker_role": "assistant",
                    "content": "Standard shipping takes 3-5 business days.",
                    "start_time_ms": 9500,
                },
            ],
        )
        chat_call_execution.provider_call_data = {
            "livekit": {
                "tool_calls": [
                    {
                        "span_id": "span-list",
                        "name": "list_faq_topics",
                        "arguments": None,
                        "ok": True,
                        "error": "",
                        "result": ["return_policy", "shipping_time"],
                        "start_time_ms": 7400,
                        "call_execution_id": str(chat_call_execution.id),
                    },
                    {
                        "span_id": "span-lookup",
                        "name": "lookup_faq",
                        "arguments": {"topic": "shipping_time"},
                        "ok": True,
                        "error": "",
                        "result": "Standard shipping takes 3-5 business days.",
                        "start_time_ms": 7420,
                        "call_execution_id": str(chat_call_execution.id),
                    },
                    {
                        "span_id": "span-foreign",
                        "name": "foreign_tool",
                        "arguments": {"x": 1},
                        "ok": True,
                        "result": "should not leak",
                        "start_time_ms": 7430,
                        "call_execution_id": "00000000-0000-0000-0000-000000000000",
                    },
                ]
            }
        }
        chat_call_execution.save(update_fields=["provider_call_data"])

        agent = ToolEvalAgent(llm=Mock())
        call_data = agent._get_chat_data_from_database(chat_call_execution)
        extracted = agent._extract_tool_calls(call_data)
        assert [
            (c["tool_call_id"], c["tool_name"], c["arguments"], c["result"])
            for c in extracted
        ] == [
            (
                "span-list",
                "list_faq_topics",
                {},
                ["return_policy", "shipping_time"],
            ),
            (
                "span-lookup",
                "lookup_faq",
                {"topic": "shipping_time"},
                "Standard shipping takes 3-5 business days.",
            ),
        ]
        assert any(
            item["speaker_role"] == "user" and "shipping_time" in item["content"]
            for item in extracted[0]["context_before"]
        )

        adapter_msgs = ChatToolCallAdapter().get_tool_call_transcript(
            chat_call_execution
        )
        adapter_data = agent.evaluate_tool_calls(adapter_msgs)
        assert [
            (c["tool_call_id"], c["tool_name"], c["arguments"], c["result"])
            for c in adapter_data["tool_calls_data"]
        ] == [
            (
                "span-list",
                "list_faq_topics",
                {},
                ["return_policy", "shipping_time"],
            ),
            (
                "span-lookup",
                "lookup_faq",
                {"topic": "shipping_time"},
                "Standard shipping takes 3-5 business days.",
            ),
        ]
        assert any(
            m.role == "user" and "shipping_time" in m.content for m in adapter_msgs
        )

        stub_agent = ToolEvalAgent(llm=Mock())
        stub_agent.llm.model_name = "gpt-4o-mini"
        stub_agent.llm.cost = {"total_cost": 0.0}
        stub_agent._evaluate_single_tool_call = Mock(
            return_value={"result": "Passed", "summary": "Correct tool invocation."}
        )
        with (
            patch(
                "simulate.services.test_executor.ToolEvalAgent",
                return_value=stub_agent,
            ),
            patch(
                "simulate.services.test_executor.log_and_deduct_cost_for_api_request",
                return_value=Mock(status=APICallStatusChoices.PROCESSING.value),
            ),
        ):
            TestExecutor(initialize_voice_service=False)._run_tool_evaluation(
                chat_call_execution, test_execution
            )

        chat_call_execution.refresh_from_db()
        assert chat_call_execution.tool_outputs
        names = sorted(row["name"] for row in chat_call_execution.tool_outputs.values())
        assert names == ["list_faq_topics #1", "lookup_faq #1"]
        assert all(
            row["status"] == "completed" and row["value"] == "Passed"
            for row in chat_call_execution.tool_outputs.values()
        )

    def _record_one_call(self, call_execution):
        call_execution.provider_call_data = {
            "livekit": {
                "tool_calls": [
                    {
                        "span_id": "span-order",
                        "name": "get_order",
                        "arguments": {"order_id": "42"},
                        "ok": True,
                        "result": {"status": "delivered"},
                        "start_time_ms": 7400,
                        "call_execution_id": str(call_execution.id),
                    }
                ]
            }
        }
        call_execution.save(update_fields=["provider_call_data"])

    def _contexts_around_the_call(self, call_execution):
        from ee.agenthub.tool_eval_agent.adapters import ChatToolCallAdapter
        from ee.agenthub.tool_eval_agent.tool_eval_agent import ToolEvalAgent

        agent = ToolEvalAgent(llm=Mock())
        [from_database] = agent._extract_tool_calls(
            agent._get_chat_data_from_database(call_execution)
        )
        [from_adapter] = agent.evaluate_tool_calls(
            ChatToolCallAdapter().get_tool_call_transcript(call_execution)
        )["tool_calls_data"]
        return [
            (
                [(i["speaker_role"], i["content"]) for i in call["context_before"]],
                [i["content"] for i in call["context_after"]],
            )
            for call in (from_database, from_adapter)
        ]

    @pytest.mark.requires_ee
    def test_the_scenario_task_reaches_the_judge_as_the_task(self, chat_call_execution):
        from simulate.services.alk_simulate_ingestion import _store_alk_chat_messages

        _store_alk_chat_messages(
            chat_call_execution,
            [
                {
                    "speaker_role": "task",
                    "content": "Check order 42.",
                    "start_time_ms": 1000,
                },
                {
                    "speaker_role": "assistant",
                    "content": "Order 42 is delivered.",
                    "start_time_ms": 9000,
                },
            ],
        )
        self._record_one_call(chat_call_execution)

        for before, _after in self._contexts_around_the_call(chat_call_execution):
            assert before == [("task", "Check order 42.")]

    @pytest.mark.requires_ee
    def test_an_untimed_chat_keeps_its_stored_order_around_recorded_calls(
        self, chat_call_execution
    ):
        from simulate.services.alk_simulate_ingestion import _store_alk_chat_messages

        _store_alk_chat_messages(
            chat_call_execution,
            [
                {"speaker_role": "user", "content": "Check my order 42."},
                {"speaker_role": "assistant", "content": "Order 42 is delivered."},
            ],
        )
        self._record_one_call(chat_call_execution)

        for before, after in self._contexts_around_the_call(chat_call_execution):
            assert [content for _role, content in before] == ["Check my order 42."]
            assert "Order 42 is delivered." in after

    @pytest.mark.requires_ee
    @pytest.mark.parametrize("path", ["executor", "temporal"])
    def test_a_text_call_on_a_voice_agent_is_graded_from_its_chat(
        self, path, test_execution, chat_call_execution, agent_definition
    ):
        from simulate.temporal.activities import xl

        assert agent_definition.agent_type == AgentDefinition.AgentTypeChoices.VOICE
        test_execution.run_test.enable_tool_evaluation = True
        test_execution.run_test.save(update_fields=["enable_tool_evaluation"])

        with (
            patch("simulate.services.test_executor.ToolEvalAgent") as executor_judge,
            patch(
                "ee.agenthub.tool_eval_agent.tool_eval_agent.ToolEvalAgent"
            ) as temporal_judge,
            patch(
                "ee.agenthub.tool_eval_agent.adapters.ChatToolCallAdapter"
            ) as adapter,
        ):
            executor_judge.return_value._extract_tool_calls.return_value = []
            temporal_judge.return_value.evaluate_tool_calls.return_value = {
                "tool_calls_data": [],
                "conversation_context": [],
            }
            if path == "executor":
                TestExecutor()._run_tool_evaluation(chat_call_execution, test_execution)
                read_chat = executor_judge.return_value._get_chat_data_from_database
            else:
                xl._run_tool_evaluation_standalone(chat_call_execution, test_execution)
                read_chat = adapter.return_value.get_tool_call_transcript

        read_chat.assert_called_once_with(chat_call_execution)

    @pytest.mark.requires_ee
    @pytest.mark.parametrize("path", ["executor", "temporal"])
    def test_recorded_tool_call_gets_its_column_even_when_judge_llm_is_unconfigured(
        self, path, test_execution, chat_call_execution, agent_definition
    ):
        from simulate.services.alk_simulate_ingestion import _store_alk_chat_messages
        from simulate.temporal.activities import xl

        test_execution.run_test.enable_tool_evaluation = True
        test_execution.run_test.save(update_fields=["enable_tool_evaluation"])
        _store_alk_chat_messages(
            chat_call_execution,
            [
                {"speaker_role": "user", "content": "Check my order 42."},
                {"speaker_role": "assistant", "content": "Order 42 is delivered."},
            ],
        )
        self._record_one_call(chat_call_execution)

        with patch(
            "ee.agenthub.tool_eval_agent.tool_eval_agent.LLM",
            side_effect=ValueError(
                "GOOGLE_APPLICATION_CREDENTIALS environment variable must be set"
            ),
        ):
            if path == "executor":
                TestExecutor(initialize_voice_service=False)._run_tool_evaluation(
                    chat_call_execution, test_execution
                )
            else:
                xl._run_tool_evaluation_standalone(chat_call_execution, test_execution)

        chat_call_execution.refresh_from_db()
        test_execution.refresh_from_db()
        assert [row["name"] for row in chat_call_execution.tool_outputs.values()] == [
            "get_order #1"
        ]
        assert [row["status"] for row in chat_call_execution.tool_outputs.values()] == [
            "failed"
        ]
        columns = chat_call_execution.evaluation_data["tool_column_order"]
        assert [col["column_name"] for col in columns] == ["get_order #1"]
        assert [
            col["column_name"]
            for col in test_execution.execution_metadata["column_order"]
            if col.get("type") == "tool_evaluation"
        ] == ["get_order #1"]

    @pytest.mark.requires_ee
    def test_inline_chat_tool_calls_take_precedence_over_provider_tool_calls(
        self, chat_call_execution
    ):
        from ee.agenthub.tool_eval_agent.adapters import ChatToolCallAdapter
        from ee.agenthub.tool_eval_agent.tool_eval_agent import ToolEvalAgent

        self._ingest_harness_chat(chat_call_execution)
        chat_call_execution.provider_call_data = {
            "livekit": {
                "tool_calls": [
                    {
                        "span_id": "duplicate-trace",
                        "name": "lookup_order",
                        "arguments": {"order_id": "123"},
                        "ok": True,
                        "result": {"status": "shipped"},
                    }
                ]
            }
        }
        chat_call_execution.save(update_fields=["provider_call_data"])

        agent = ToolEvalAgent(llm=Mock())
        extracted = agent._extract_tool_calls(
            agent._get_chat_data_from_database(chat_call_execution)
        )
        assert sorted(c["tool_call_id"] for c in extracted) == ["c1", "c2"]

        adapter_calls = agent.evaluate_tool_calls(
            ChatToolCallAdapter().get_tool_call_transcript(chat_call_execution)
        )["tool_calls_data"]
        assert sorted(c["tool_call_id"] for c in adapter_calls) == ["c1", "c2"]

    @pytest.mark.requires_ee
    @pytest.mark.parametrize(
        "offsets",
        [
            (None, None, None, None, None),
            (1000, 2000, 2500, 3000, 4000),
            (1000, 2000, 2000, 2000, 2000),
            (1000, 2000, None, None, 4000),
            (None, None, 2500, None, None),
        ],
        ids=["untimed", "timed", "same-time", "calls-untimed", "only-calls-timed"],
    )
    def test_inline_tool_calls_keep_their_stored_order_whatever_is_timed(
        self, offsets, chat_call_execution
    ):
        from ee.agenthub.tool_eval_agent.adapters import ChatToolCallAdapter
        from ee.agenthub.tool_eval_agent.tool_eval_agent import ToolEvalAgent
        from simulate.services.alk_simulate_ingestion import _store_alk_chat_messages

        segments = [
            {"speaker_role": "user", "content": "Where are my orders?"},
            {"speaker_role": "assistant", "content": "Let me check."},
            {
                "speaker_role": "tool_calls",
                "content": "",
                "tool_calls": [
                    {"id": "c1", "name": "lookup_order", "arguments": {"id": "1"}},
                    {"id": "c2", "name": "lookup_order", "arguments": {"id": "2"}},
                ],
            },
            {"speaker_role": "tool_call_result", "content": "shipped"},
            {"speaker_role": "assistant", "content": "The first one shipped."},
        ]
        _store_alk_chat_messages(
            chat_call_execution,
            [
                segment if offset is None else {**segment, "start_time_ms": offset}
                for segment, offset in zip(segments, offsets, strict=True)
            ],
        )

        agent = ToolEvalAgent(llm=Mock())
        for calls in (
            agent._extract_tool_calls(
                agent._get_chat_data_from_database(chat_call_execution)
            ),
            agent.evaluate_tool_calls(
                ChatToolCallAdapter().get_tool_call_transcript(chat_call_execution)
            )["tool_calls_data"],
        ):
            assert [(c["tool_call_id"], c["result"]) for c in calls] == [
                ("c1", "shipped"),
                ("c2", None),
            ]
            for call in calls:
                assert [i["content"] for i in call["context_before"]] == [
                    "Let me check."
                ]
            assert [i["content"] for i in calls[0]["context_after"]] == [
                "The first one shipped."
            ]

    @pytest.mark.requires_ee
    def test_livekit_voice_adapter_keeps_dropping_null_arguments(
        self, chat_call_execution
    ):
        from ee.agenthub.tool_eval_agent.adapters import LiveKitToolCallAdapter

        chat_call_execution.provider_call_data = {
            "livekit": {
                "tool_calls": [
                    {
                        "span_id": "voice-null-args",
                        "name": "list_faq_topics",
                        "arguments": None,
                        "ok": True,
                        "result": ["shipping_time"],
                        "start_time_ms": 1000,
                        "call_execution_id": str(chat_call_execution.id),
                    },
                    {
                        "span_id": "voice-dict-args",
                        "name": "lookup_faq",
                        "arguments": {"topic": "shipping_time"},
                        "ok": True,
                        "result": "3-5 business days",
                        "start_time_ms": 2000,
                        "call_execution_id": str(chat_call_execution.id),
                    },
                ]
            }
        }
        chat_call_execution.save(update_fields=["provider_call_data"])

        messages = LiveKitToolCallAdapter().get_tool_call_transcript(
            chat_call_execution
        )
        tool_calls = [m for m in messages if m.role == "tool_call"]
        assert [(m.tool_call_id, m.content, m.arguments) for m in tool_calls] == [
            ("voice-dict-args", "lookup_faq", {"topic": "shipping_time"})
        ]


# --- Grading a harness run's evals again ------------------------------------


def _owned_by_a_harness_environment(run_test):
    """Link the run test to a harness job, as registering an environment's
    scenarios does; only then is it a harness run."""
    from datetime import timedelta

    from django.utils import timezone

    from simulate.models import HostedHarnessJob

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


def _template_asking_for(organization, required_keys, owner="system"):
    return EvalTemplate.objects.create(
        name=f"template_{uuid.uuid4().hex[:6]}",
        config={"required_keys": list(required_keys), "prompt": "Grade it"},
        owner=owner,
        organization=organization,
    )


def _grade(call_execution, configs):
    """Run the grader for this call and these configs, the way a re-grade does."""
    TestExecutor(initialize_voice_service=False)._run_simulate_evaluations(
        call_execution,
        eval_config_ids=[str(config.id) for config in configs],
        skip_existing=False,
    )


_HARNESS_REFRESH_REASON = (
    "The harness scores this evaluation during the call. "
    "Only rerunning the call refreshes it."
)


@pytest.mark.django_db
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
@patch("simulate.services.test_executor.decide_processing_skip", lambda **_: _NoSkip)
@patch.object(TestExecutor, "_get_call_transcript_data")
@patch("simulate.services.test_executor.run_eval_func")
@pytest.mark.parametrize(
    ("required_keys", "expected"),
    [
        (["conversation"], {"conversation": "Hello. Yes, order 123 shipped."}),
        (
            ["conversation", "agent_prompt"],
            {
                "conversation": "Hello. Yes, order 123 shipped.",
                "agent_prompt": "You are a helpful agent.",
            },
        ),
    ],
    ids=["transcript", "transcript-and-instructions"],
)
def test_a_suite_eval_on_a_harness_run_is_graded_with_the_harness_inputs(
    mock_run,
    mock_transcript,
    required_keys,
    expected,
    run_test,
    call_execution,
    transcript_data,
    organization,
):
    _no_tool_eval(run_test)
    _owned_by_a_harness_environment(run_test)
    mock_transcript.return_value = transcript_data
    mock_run.return_value = _SUCCESS_STUB
    suite = _make_eval({}, run_test, _template_asking_for(organization, required_keys))

    _grade(call_execution, [suite])

    assert mock_run.call_count == 1
    assert mock_run.call_args.kwargs["mappings"] == expected
    suite.refresh_from_db()
    call_execution.refresh_from_db()
    assert suite.mapping == {}
    assert call_execution.eval_outputs[str(suite.id)]["output"] == "8"


@pytest.mark.django_db
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
@patch("simulate.services.test_executor.decide_processing_skip", lambda **_: _NoSkip)
@patch.object(TestExecutor, "_get_call_transcript_data")
@patch("simulate.services.test_executor.run_eval_func")
def test_each_config_on_a_harness_run_is_graded_with_its_own_mapping(
    mock_run,
    mock_transcript,
    run_test,
    call_execution,
    transcript_data,
    organization,
):
    """A person's eval keeps its own mapping, a suite eval gets the harness
    inputs, and a per-scenario claim, which only the harness can judge, is
    left with the skipped payload instead of a pending placeholder."""
    _no_tool_eval(run_test)
    _owned_by_a_harness_environment(run_test)
    mock_transcript.return_value = transcript_data
    mock_run.return_value = _SUCCESS_STUB
    suite = _make_eval(
        {}, run_test, _template_asking_for(organization, ["conversation"])
    )
    mapped = _make_eval(
        {"output": "transcript"},
        run_test,
        _template_asking_for(organization, ["output"], owner="user"),
    )
    claim = _make_eval(
        {}, run_test, _template_asking_for(organization, ["conversation"], "user")
    )
    call_execution.eval_outputs = {
        str(config.id): {"status": "pending"} for config in (suite, mapped, claim)
    }
    call_execution.save(update_fields=["eval_outputs"])

    _grade(call_execution, [suite, mapped, claim])

    graded = sorted(
        (call.kwargs["mappings"] for call in mock_run.call_args_list),
        key=lambda mappings: sorted(mappings),
    )
    assert graded == [
        {"conversation": "Hello. Yes, order 123 shipped."},
        {"output": "Hello. Yes, order 123 shipped."},
    ]
    call_execution.refresh_from_db()
    assert call_execution.eval_outputs[str(claim.id)] == _skipped_payload(
        claim, _HARNESS_REFRESH_REASON
    )
    for config in (suite, mapped):
        assert call_execution.eval_outputs[str(config.id)]["output"] == "8"
    for config in (suite, mapped, claim):
        config.refresh_from_db()
    assert (suite.mapping, claim.mapping) == ({}, {})
    assert mapped.mapping == {"output": "transcript"}


@pytest.mark.django_db
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
@patch("simulate.services.test_executor.decide_processing_skip", lambda **_: _NoSkip)
@patch.object(TestExecutor, "_get_call_transcript_data")
@patch.object(TestExecutor, "_run_single_simulate_evaluation")
@pytest.mark.parametrize(
    ("mapping", "asks_who_owns_the_run"),
    [({"conversation": "call.transcript"}, False), ({}, True)],
    ids=["mapped", "empty-mapping"],
)
def test_a_native_run_grades_every_config_exactly_as_before(
    mock_single,
    mock_transcript,
    mapping,
    asks_who_owns_the_run,
    run_test,
    call_execution,
    transcript_data,
    organization,
):
    _no_tool_eval(run_test)
    mock_transcript.return_value = transcript_data
    config = _make_eval(
        mapping, run_test, _template_asking_for(organization, ["conversation"])
    )

    with patch(
        "simulate.services.test_executor.is_harness_run_test", return_value=False
    ) as harness_lookup:
        _grade(call_execution, [config])

    mock_single.assert_called_once_with(config, call_execution, transcript_data)
    assert harness_lookup.called is asks_who_owns_the_run


@pytest.mark.django_db
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
def test_the_bulk_task_dispatches_ids_alone(run_test, call_execution, eval_template):
    from simulate.services.test_executor import run_new_evals_on_call_executions_task

    cfg = _make_eval({}, run_test, eval_template)

    with patch(
        "simulate.services.test_executor._run_simulate_evaluations_task.apply_async"
    ) as spy:
        run_new_evals_on_call_executions_task._original_func(
            [str(call_execution.id)], [str(cfg.id)]
        )

    spy.assert_called_once_with(
        args=(str(call_execution.id),),
        kwargs={"eval_config_ids": [str(cfg.id)], "skip_existing": False},
    )


def test_the_eval_tasks_take_only_ids_and_flags():
    """A job sent by a server older or newer than the worker binds the same
    arguments, so nothing new may be added to what crosses the queue."""
    from simulate.services.test_executor import run_new_evals_on_call_executions_task

    assert list(
        inspect.signature(_run_simulate_evaluations_task._original_func).parameters
    ) == ["call_execution_id", "eval_config_ids", "skip_existing", "expected_reset"]
    assert list(
        inspect.signature(
            run_new_evals_on_call_executions_task._original_func
        ).parameters
    ) == ["call_execution_ids", "eval_config_ids"]


# --- An eval removed while its grading was queued ----------------------------


@pytest.mark.django_db
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
@patch("simulate.services.test_executor.decide_processing_skip", lambda **_: _NoSkip)
@patch.object(TestExecutor, "_get_call_transcript_data")
@patch("simulate.services.test_executor.run_eval_func")
@pytest.mark.parametrize(
    ("removal", "stored"),
    [
        ("soft-deleted", {"status": "pending"}),
        ("gone", {"status": "pending"}),
        ("soft-deleted", {"output": "Passed", "status": "completed"}),
    ],
    ids=["removed-placeholder", "missing-placeholder", "removed-verdict-kept"],
)
def test_an_eval_removed_before_its_grader_ran_leaves_no_placeholder(
    mock_run,
    mock_transcript,
    removal,
    stored,
    run_test,
    test_execution,
    call_execution,
    transcript_data,
    eval_template,
):
    _no_tool_eval(run_test)
    mock_transcript.return_value = transcript_data
    mock_run.return_value = _SUCCESS_STUB
    kept = _make_eval({"x": "call.transcript"}, run_test, eval_template)
    removed = _make_eval({"x": "call.transcript"}, run_test, eval_template)
    removed_id = str(removed.id)
    call_execution.eval_outputs = {
        str(kept.id): {"status": "pending"},
        removed_id: dict(stored),
    }
    call_execution.call_metadata = {"eval_started": True, "eval_completed": False}
    call_execution.save(update_fields=["eval_outputs", "call_metadata"])
    test_execution.status = TestExecution.ExecutionStatus.EVALUATING
    test_execution.save(update_fields=["status"])
    if removal == "soft-deleted":
        SimulateEvalConfig.objects.filter(id=removed.id).update(deleted=True)
    else:
        SimulateEvalConfig.all_objects.filter(id=removed.id).delete()

    assert (
        _run_simulate_evaluations_task._original_func(
            str(call_execution.id),
            eval_config_ids=[str(kept.id), removed_id],
            skip_existing=False,
        )
        is True
    )

    call_execution.refresh_from_db()
    test_execution.refresh_from_db()
    assert mock_run.call_count == 1
    assert call_execution.eval_outputs[str(kept.id)]["output"] == "8"
    if stored.get("status") == "pending":
        assert removed_id not in call_execution.eval_outputs
    else:
        assert call_execution.eval_outputs[removed_id] == stored
    assert call_execution.call_metadata["eval_completed"] is True
    assert test_execution.status == TestExecution.ExecutionStatus.COMPLETED


def _awaiting_regrade(call_execution, test_execution, configs):
    """The state the re-grade request leaves before the bulk task runs."""
    call_execution.eval_outputs = {
        **(call_execution.eval_outputs or {}),
        **{str(config.id): {"status": "pending"} for config in configs},
    }
    call_execution.call_metadata = {"eval_started": True, "eval_completed": False}
    call_execution.save(update_fields=["eval_outputs", "call_metadata"])
    test_execution.status = TestExecution.ExecutionStatus.EVALUATING
    test_execution.save(update_fields=["status"])


def _grade_inline(*, args, kwargs):
    _run_simulate_evaluations_task._original_func(*args, **kwargs)
    return SimpleNamespace(id=f"inline-{args[0]}")


@pytest.mark.django_db
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
@patch.object(TestExecutor, "_run_tool_evaluation")
@pytest.mark.parametrize(
    "tool_evaluation", [False, True], ids=["tools-off", "tools-on"]
)
@pytest.mark.parametrize("removal", ["soft-deleted", "gone"])
def test_a_regrade_whose_every_eval_was_removed_still_finishes_the_run(
    mock_tool_eval,
    tool_evaluation,
    removal,
    run_test,
    test_execution,
    call_execution,
    eval_template,
):
    from simulate.services.test_executor import run_new_evals_on_call_executions_task

    run_test.enable_tool_evaluation = tool_evaluation
    run_test.save(update_fields=["enable_tool_evaluation"])
    cfg = _make_eval({"x": "call.transcript"}, run_test, eval_template)
    cfg_id = str(cfg.id)
    _awaiting_regrade(call_execution, test_execution, [cfg])
    if removal == "soft-deleted":
        SimulateEvalConfig.objects.filter(id=cfg.id).update(deleted=True)
    else:
        SimulateEvalConfig.all_objects.filter(id=cfg.id).delete()

    with patch(
        "simulate.services.test_executor._run_simulate_evaluations_task.apply_async",
        side_effect=_grade_inline,
    ):
        run_new_evals_on_call_executions_task._original_func(
            [str(call_execution.id)], [cfg_id]
        )

    call_execution.refresh_from_db()
    test_execution.refresh_from_db()
    assert cfg_id not in call_execution.eval_outputs
    assert call_execution.call_metadata["eval_completed"] is True
    assert test_execution.status == TestExecution.ExecutionStatus.COMPLETED
    mock_tool_eval.assert_not_called()


@pytest.mark.django_db
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
@patch("simulate.services.test_executor.decide_processing_skip", lambda **_: _NoSkip)
@patch.object(TestExecutor, "_get_call_transcript_data")
@patch("simulate.services.test_executor.run_eval_func")
@pytest.mark.parametrize("failing", ["one-of-two", "every-call"])
def test_a_call_whose_grader_could_not_be_started_does_not_hold_the_run(
    mock_run,
    mock_transcript,
    failing,
    run_test,
    test_execution,
    call_execution,
    scenario,
    agent_version,
    transcript_data,
    eval_template,
):
    from simulate.services.test_executor import run_new_evals_on_call_executions_task

    _no_tool_eval(run_test)
    mock_transcript.return_value = transcript_data
    mock_run.return_value = _SUCCESS_STUB
    cfg = _make_eval({"x": "call.transcript"}, run_test, eval_template)
    cfg_id = str(cfg.id)
    other_call = CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        phone_number="+15551230001",
        status=CallExecution.CallStatus.COMPLETED,
        agent_version=agent_version,
        duration_seconds=120,
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
    )
    for call in (call_execution, other_call):
        _awaiting_regrade(call, test_execution, [cfg])
    not_started = {str(other_call.id)}
    if failing == "every-call":
        not_started.add(str(call_execution.id))

    def dispatch(*, args, kwargs):
        if args[0] in not_started:
            raise ConnectionError("temporal unavailable")
        return _grade_inline(args=args, kwargs=kwargs)

    with patch(
        "simulate.services.test_executor._run_simulate_evaluations_task.apply_async",
        side_effect=dispatch,
    ):
        run_new_evals_on_call_executions_task._original_func(
            [str(call_execution.id), str(other_call.id)], [cfg_id]
        )

    test_execution.refresh_from_db()
    for call in (call_execution, other_call):
        call.refresh_from_db()
        output = call.eval_outputs[cfg_id]
        if str(call.id) in not_started:
            assert output["status"] == StatusType.FAILED.value
            assert output["reason"] == "Grading could not be started."
            assert output["name"] == cfg.name
        else:
            assert output["status"] == StatusType.COMPLETED.value
            assert output["output"] == "8"
        assert call.call_metadata["eval_completed"] is True
    assert mock_run.call_count == 2 - len(not_started)
    assert test_execution.status == TestExecution.ExecutionStatus.COMPLETED


@pytest.mark.django_db
@pytest.mark.parametrize("runner", [_run, _run_xl])
@pytest.mark.parametrize("source", ["voice_recording", "call.voice_recording"])
def test_audio_signal_metrics_uses_agent_recording(
    runner,
    source,
    run_test,
    call_execution,
    transcript_data,
    eval_template,
    monkeypatch,
):
    monkeypatch.setattr(
        "simulate.services.test_executor.close_old_connections", lambda: None
    )
    monkeypatch.setattr(
        "simulate.temporal.activities.xl.close_old_connections", lambda: None
    )
    eval_template.name = "audio_signal_metrics"
    eval_template.owner = "system"
    eval_template.save()
    ec = _make_eval({"input_audio": source}, run_test, eval_template)
    target = (
        "simulate.services.test_executor.run_eval_func"
        if runner is _run
        else "model_hub.views.utils.evals.run_eval_func"
    )
    with patch(target, return_value=_SUCCESS_STUB) as evaluate:
        runner(ec, call_execution, transcript_data)
    assert (
        evaluate.call_args.kwargs["mappings"]["input_audio"]
        == transcript_data["assistant_recording"]
    )
    ec.refresh_from_db()
    assert ec.mapping == {"input_audio": source}


@pytest.mark.django_db
@pytest.mark.parametrize("runner", [_run, _run_xl])
def test_audio_signal_metrics_does_not_fall_back_to_combined_audio(
    runner, run_test, call_execution, transcript_data, eval_template, monkeypatch
):
    monkeypatch.setattr(
        "simulate.services.test_executor.close_old_connections", lambda: None
    )
    monkeypatch.setattr(
        "simulate.temporal.activities.xl.close_old_connections", lambda: None
    )
    eval_template.name = "audio_signal_metrics"
    eval_template.owner = "system"
    eval_template.save()
    ec = _make_eval({"input_audio": "voice_recording"}, run_test, eval_template)
    transcript_data["assistant_recording"] = ""
    target = (
        "simulate.services.test_executor.run_eval_func"
        if runner is _run
        else "model_hub.views.utils.evals.run_eval_func"
    )
    with patch(target, return_value=_SUCCESS_STUB) as evaluate:
        with pytest.raises(ValueError, match="assistant_recording") as error:
            runner(ec, call_execution, transcript_data)
    evaluate.assert_not_called()
    assert "Map it to call.voice_recording" not in str(error.value)


@pytest.mark.parametrize(
    "owner,name,source,expected",
    [
        ("system", "audio_signal_metrics", "voice_recording", "assistant_recording"),
        (
            "system",
            "audio_signal_metrics",
            "call.voice_recording",
            "assistant_recording",
        ),
        ("user", "audio_signal_metrics", "voice_recording", "voice_recording"),
        ("system", "other_audio_eval", "voice_recording", "voice_recording"),
        ("system", "audio_signal_metrics", "customer_recording", "customer_recording"),
    ],
)
def test_audio_signal_metrics_mapping_surfaces(owner, name, source, expected):
    from simulate.services.harness_evals import (
        eval_entry,
        regrade_mapping,
        resolve_eval_mapping,
    )

    template = SimpleNamespace(
        owner=owner, name=name, config={"required_keys": ["input_audio"]}
    )
    mapping = {"input_audio": source}
    assert regrade_mapping(
        SimpleNamespace(eval_template=template, mapping=mapping)
    ) == {"input_audio": expected}
    assert mapping == {"input_audio": source}
    if source == "voice_recording":
        assert resolve_eval_mapping(template, "voice") == {"input_audio": expected}
    assert resolve_eval_mapping(template, "text") is None
    assert regrade_mapping(SimpleNamespace(eval_template=template, mapping={})) is None
    template.description = ""
    template.eval_tags = ["Audio"]
    template.eval_type = "code"
    entry = eval_entry(template, mapping, "voice")
    assert entry["inputs"][0]["source"] == expected
    if expected == "assistant_recording":
        assert entry["inputs"][0]["label"] == "Agent recording"


@pytest.mark.django_db
@pytest.mark.parametrize("assistant_url", ["s3://bucket/hosted-agent.wav", ""])
def test_audio_signal_metrics_reads_hosted_agent_track(call_execution, assistant_url):
    from simulate.temporal.activities.xl import _build_transcript_data

    call_execution.provider_call_data = {}
    call_execution.call_metadata = {
        "hosted_harness_artifacts": {"recording_assistant": {"url": assistant_url}}
    }
    executor = TestExecutor()
    executor.voice_service_manager = None
    assert (
        executor._get_call_transcript_data(call_execution, url_save_only=True)[
            "assistant_recording"
        ]
        == assistant_url
    )
    assert (
        _build_transcript_data(call_execution)["assistant_recording"] == assistant_url
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "owner,expected", [("system", "assistant_recording"), ("user", "voice_recording")]
)
def test_audio_signal_metrics_saved_mapping_responses(
    run_test, eval_template, organization, owner, expected
):
    from simulate.serializers.run_test import SimulateEvalConfigSimpleSerializer
    from simulate.views.run_test import GetEvalConfigStructureView

    eval_template.name = "audio_signal_metrics"
    eval_template.owner = owner
    eval_template.config = {"required_keys": ["input_audio"]}
    eval_template.save()
    ec = _make_eval({"input_audio": "voice_recording"}, run_test, eval_template)
    data = SimulateEvalConfigSimpleSerializer(ec).data
    assert data["mapping"] == {"input_audio": expected}
    response = GetEvalConfigStructureView()._get_previously_configured_structure(
        ec, organization
    )
    assert response.status_code == 200
    assert response.data["result"]["eval"]["mapping"] == {"input_audio": expected}
    ec.refresh_from_db()
    assert ec.mapping == {"input_audio": "voice_recording"}


@pytest.mark.django_db
@pytest.mark.parametrize(
    "runner,target",
    [
        pytest.param(
            _run,
            "simulate.services.test_executor.run_eval_func",
            id="test_executor",
        ),
        pytest.param(
            _run_xl,
            "model_hub.views.utils.evals.run_eval_func",
            id="xl",
        ),
    ],
)
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
@patch("simulate.temporal.activities.xl.close_old_connections", lambda: None)
def test_graders_tolerate_scenario_with_null_dataset(
    runner,
    target,
    organization,
    workspace,
    agent_definition,
    run_test,
    test_execution,
    call_execution,
    transcript_data,
    eval_template,
):
    datasetless = Scenarios.objects.create(
        name="Datasetless Scenario",
        description="Scenario with no dataset attached",
        source="manual",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        dataset=None,
        agent_definition=agent_definition,
        status=StatusType.COMPLETED.value,
    )
    test_execution.scenario_ids = [str(datasetless.id)]
    test_execution.save(update_fields=["scenario_ids"])
    ec = _make_eval({"conversation": "call.transcript"}, run_test, eval_template)

    with patch(target, return_value=_SUCCESS_STUB) as mock_run:
        runner(ec, call_execution, transcript_data)

    assert mock_run.call_args.kwargs["mappings"]["conversation"] == (
        "Hello. Yes, order 123 shipped."
    )
    call_execution.refresh_from_db()
    assert call_execution.eval_outputs[str(ec.id)]["output"] == "8"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "runner,target",
    [
        pytest.param(
            _run,
            "simulate.services.test_executor.run_eval_func",
            id="test_executor",
        ),
        pytest.param(
            _run_xl,
            "model_hub.views.utils.evals.run_eval_func",
            id="xl",
        ),
    ],
)
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
@patch("simulate.temporal.activities.xl.close_old_connections", lambda: None)
def test_graders_resolve_dataset_column_from_call_row_id_when_metadata_empty(
    runner,
    target,
    dataset_for_scenario,
    run_test,
    call_execution,
    transcript_data,
    eval_template,
):
    col_id = dataset_for_scenario.column_order[0]
    row = Row.objects.filter(dataset=dataset_for_scenario).first()
    call_execution.row_id = row.id
    call_execution.save(update_fields=["row_id"])
    call_execution.call_metadata = None
    ec = _make_eval({"situation": col_id}, run_test, eval_template)

    with patch(target, return_value=_SUCCESS_STUB) as mock_run:
        runner(ec, call_execution, transcript_data)

    assert mock_run.call_args.kwargs["mappings"]["situation"] == "row value"


@pytest.mark.django_db
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
def test_executor_failure_records_fixed_reason_and_preserves_provider_key_rejected(
    run_test, call_execution, transcript_data, eval_template
):
    from structlog.testing import capture_logs

    from model_hub.services.provider_key_auth import ProviderKeyRejectedError
    from model_hub.views.utils.evals import EVALUATION_FAILED_REASON
    from tfc.utils.error_codes import get_error_message

    key_err = ProviderKeyRejectedError("openai")
    ec_key = _make_eval({"conversation": "call.transcript"}, run_test, eval_template)
    with patch(
        "simulate.services.test_executor.run_eval_func",
        side_effect=key_err,
    ):
        with pytest.raises(ProviderKeyRejectedError):
            _run(ec_key, call_execution, transcript_data)
    call_execution.refresh_from_db()
    assert call_execution.eval_outputs[str(ec_key.id)]["reason"] == str(key_err)
    assert "Settings > AI Providers" in str(key_err)

    ec_empty = _make_eval({"conversation": "call.transcript"}, run_test, eval_template)
    with patch(
        "simulate.services.test_executor.run_eval_func",
        side_effect=ValueError(""),
    ):
        with pytest.raises(ValueError):
            _run(ec_empty, call_execution, transcript_data)
    call_execution.refresh_from_db()
    assert (
        call_execution.eval_outputs[str(ec_empty.id)]["reason"]
        == EVALUATION_FAILED_REASON
    )

    secret_body = "SECRET_PROVIDER_BODY_99182"
    ec_leak = _make_eval({"conversation": "call.transcript"}, run_test, eval_template)
    with (
        patch(
            "simulate.services.test_executor.run_eval_func",
            side_effect=ValueError(f"provider replied 500: {secret_body}"),
        ),
        capture_logs() as logs,
    ):
        with pytest.raises(ValueError):
            _run(ec_leak, call_execution, transcript_data)
    call_execution.refresh_from_db()
    assert (
        call_execution.eval_outputs[str(ec_leak.id)]["reason"]
        == EVALUATION_FAILED_REASON
    )
    assert all(secret_body not in str(entry) for entry in logs)

    ec_mismatch = _make_eval({"x": str(uuid.uuid4())}, run_test, eval_template)
    with pytest.raises(ValueError):
        _run(ec_mismatch, call_execution, transcript_data)
    call_execution.refresh_from_db()
    assert (
        "Column mapping mismatch"
        in call_execution.eval_outputs[str(ec_mismatch.id)]["reason"]
    )

    ec_credits = _make_eval(
        {"conversation": "call.transcript"}, run_test, eval_template
    )
    with patch(
        "simulate.services.test_executor.run_eval_func",
        return_value="insufficient_credits: private tail text",
    ):
        with pytest.raises(ValueError):
            _run(ec_credits, call_execution, transcript_data)
    call_execution.refresh_from_db()
    assert call_execution.eval_outputs[str(ec_credits.id)]["reason"] == (
        get_error_message("INSUFFICIENT_CREDITS")
    )
    assert (
        "private tail text"
        not in call_execution.eval_outputs[str(ec_credits.id)]["reason"]
    )


@pytest.mark.django_db
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
def test_concurrent_single_eval_writes_do_not_clobber_sibling_eval_output(
    run_test, call_execution, transcript_data, eval_template
):
    from model_hub.utils.eval_input_validation import MissingEvalInputError
    from simulate.services.evaluation_denials import record_evaluation_denial
    from simulate.utils.processing_outcomes import record_missing_eval_input
    from tfc.utils.evaluation_denials import EvaluationRateLimited

    ec_one = _make_eval({"conversation": "call.transcript"}, run_test, eval_template)
    ec_two = _make_eval({"conversation": "call.transcript"}, run_test, eval_template)
    ec_denied = _make_eval({"conversation": "call.transcript"}, run_test, eval_template)
    ec_missing = _make_eval(
        {"conversation": "call.transcript"}, run_test, eval_template
    )
    ec_harness = _make_eval({}, run_test, eval_template)

    stale_two = CallExecution.objects.get(id=call_execution.id)
    stale_denied = CallExecution.objects.get(id=call_execution.id)
    stale_missing = CallExecution.objects.get(id=call_execution.id)
    stale_harness = CallExecution.objects.get(id=call_execution.id)

    with patch(
        "simulate.services.test_executor.run_eval_func", return_value=_SUCCESS_STUB
    ):
        _run(ec_one, call_execution, transcript_data)
        _run(ec_two, stale_two, transcript_data)

    record_evaluation_denial(stale_denied, ec_denied, EvaluationRateLimited())
    returned = record_missing_eval_input(
        stale_missing,
        ec_missing,
        MissingEvalInputError("empty input", fields=["context"]),
    )
    assert returned is not None
    TestExecutor(initialize_voice_service=False)._mark_eval_left_to_the_harness(
        stale_harness, ec_harness
    )

    call_execution.refresh_from_db()
    assert str(ec_one.id) in call_execution.eval_outputs
    assert str(ec_two.id) in call_execution.eval_outputs
    assert str(ec_denied.id) in call_execution.eval_outputs
    assert str(ec_missing.id) in call_execution.eval_outputs
    assert str(ec_harness.id) in call_execution.eval_outputs


@pytest.mark.requires_ee
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("provider", ["livekit", "livekit_bridge"])
def test_livekit_voice_tools_reach_judge_once(
    call_execution, test_execution, agent_version, run_test, legacy, provider
):
    from simulate.temporal.activities.xl import _run_tool_evaluation_standalone
    from tfc.constants.api_calls import APICallStatusChoices

    run_test.enable_tool_evaluation = True
    run_test.save(update_fields=["enable_tool_evaluation"])
    agent_version.configuration_snapshot = {"provider": provider}
    agent_version.save(update_fields=["configuration_snapshot"])
    call_execution.transcripts.create(speaker_role="user", content="Track parcel")
    rows = [
        {
            "name": "lookup",
            "tool_call_id": f"lookup-{index}",
            "arguments": {"parcel": index},
            "result": {"state": state},
            "start_time_ms": index * 1000,
            "at": 1700000000 + index,
            "ended_at": 1700000000.5 + index,
        }
        for index, state in enumerate(["sent", "received"], 1)
    ]
    call_execution.provider_call_data = {"livekit": {"tool_calls": rows}}
    call_execution.tool_outputs = {}
    call_execution.save(update_fields=["provider_call_data", "tool_outputs"])
    stale = CallExecution.objects.get(pk=call_execution.pk)
    evaluate = (
        TestExecutor(initialize_voice_service=False)._run_tool_evaluation
        if legacy
        else _run_tool_evaluation_standalone
    )
    billing = (
        "simulate.services.test_executor" if legacy else "ee.usage.utils.usage_entries"
    )
    with (
        patch("ee.agenthub.tool_eval_agent.tool_eval_agent.LLM") as model,
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=SimpleNamespace(allowed=True),
        ),
        patch(
            f"{billing}.log_and_deduct_cost_for_api_request",
            return_value=SimpleNamespace(status=APICallStatusChoices.PROCESSING.value),
        ) as charge,
        patch("ee.usage.services.emitter.emit"),
    ):
        model.return_value.model_name = "test-judge"
        model.return_value.cost = {}
        completion = model.return_value._get_completion_content
        completion.return_value = '{"result":true,"summary":"matched"}'
        evaluate(call_execution, test_execution)
        evaluate(stale, test_execution)
    assert charge.call_count == 2
    assert completion.call_count == 6
    for index, state in enumerate(["sent", "received"], 1):
        prompt = completion.call_args_list[(index - 1) * 3].kwargs["messages"][0][
            "content"
        ]
        assert f"Tool Call ID: lookup-{index}" in prompt
        assert f'"parcel": {index}' in prompt
        assert f'"state": "{state}"' in prompt
        assert "Execution Time: 500 ms" in prompt
        assert "Track parcel" in prompt
    call_execution.refresh_from_db()
    columns = call_execution.evaluation_data["tool_column_order"]
    assert [column["column_name"] for column in columns] == ["lookup #1", "lookup #2"]
    for column in columns:
        output = call_execution.tool_outputs[column["id"]]
        assert output["status"] == "completed"
        assert output["value"] is True
        assert output["reason"] == "matched"


@pytest.mark.requires_ee
@pytest.mark.parametrize(
    "rows",
    [
        None,
        [],
        "bad",
        [None, {}, {"name": " "}, {"name": "other", "call_execution_id": "foreign"}],
    ],
)
def test_livekit_empty_or_invalid_trace_is_not_scored(call_execution, rows):
    from ee.agenthub.tool_eval_agent.adapters import get_tool_call_adapter

    call_execution.provider_call_data = {"livekit": {"tool_calls": rows}}
    assert (
        get_tool_call_adapter("livekit").get_tool_call_transcript(call_execution) == []
    )


@pytest.mark.requires_ee
def test_livekit_trace_keeps_empty_failed_and_missing_results_distinct(call_execution):
    from ee.agenthub.tool_eval_agent.adapters import get_tool_call_adapter
    from ee.agenthub.tool_eval_agent.tool_eval_agent import ToolEvalAgent

    first = {"span_id": "a", "name": "lookup", "arguments": '{"n":1}', "result": ""}
    rows = [
        first,
        first,
        {"name": "lookup", "arguments": {"n": 2}, "ok": False, "error": "timeout"},
        {"name": "lookup", "arguments": {"n": 3}},
        {"name": "lookup", "arguments": {"n": 4}, "result": False},
    ]
    call_execution.provider_call_data = {"livekit": {"tool_calls": rows}}
    messages = get_tool_call_adapter("livekit_bridge").get_tool_call_transcript(
        call_execution
    )
    calls = ToolEvalAgent(llm=Mock()).evaluate_tool_calls(messages)["tool_calls_data"]
    assert [row["arguments"]["n"] for row in calls] == [1, 2, 3, 4]
    assert calls[0]["tool_call_id"] == "a"
    assert len({row["tool_call_id"] for row in calls}) == 4
    assert calls[0]["result"] == ""
    assert calls[1]["result"] == {"ok": False, "error": "timeout"}
    assert calls[2]["result"] is None
    assert calls[2]["result_timestamp_ms"] is None
    assert calls[3]["result"] is False


@pytest.mark.requires_ee
def test_livekit_voice_rerun_ignores_stale_call(
    call_execution, test_execution, run_test
):
    from simulate.temporal.activities.xl import _run_tool_evaluation_standalone
    from tfc.constants.api_calls import APICallStatusChoices

    run_test.enable_tool_evaluation = True
    run_test.save(update_fields=["enable_tool_evaluation"])
    call_execution.tool_outputs = {}
    call_execution.call_metadata = {"hosted_target_provider": "livekit"}
    call_execution.provider_call_data = {
        "livekit": {"tool_calls": [{"name": "previous"}]}
    }
    call_execution.save()
    stale = CallExecution.objects.get(pk=call_execution.pk)
    call_execution.reset_to_default()
    call_execution.provider_call_data = {
        "livekit": {"tool_calls": [{"name": "current", "result": "done"}]}
    }
    call_execution.status = CallExecution.CallStatus.COMPLETED
    call_execution.save()
    with (
        patch("ee.agenthub.tool_eval_agent.tool_eval_agent.LLM") as model,
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=SimpleNamespace(allowed=True),
        ),
        patch(
            "ee.usage.utils.usage_entries.log_and_deduct_cost_for_api_request",
            return_value=SimpleNamespace(status=APICallStatusChoices.PROCESSING.value),
        ) as charge,
        patch("ee.usage.services.emitter.emit"),
    ):
        model.return_value.model_name = "test-judge"
        model.return_value.cost = {}
        model.return_value._get_completion_content.return_value = (
            '{"result":true,"summary":"matched"}'
        )
        _run_tool_evaluation_standalone(stale, test_execution)
        charge.assert_not_called()
        test_execution.refresh_from_db()
        assert not (test_execution.execution_metadata or {}).get("column_order")
        _run_tool_evaluation_standalone(call_execution, test_execution)
        charge.assert_called_once()
        assert charge.call_args.kwargs["config"]["tool_name"] == "current"
    call_execution.refresh_from_db()
    assert [item["name"] for item in call_execution.tool_outputs.values()] == [
        "current #1"
    ]


@pytest.mark.requires_ee
@pytest.mark.parametrize("case", ["disabled", "wrong_room", "empty", "other_target"])
def test_livekit_voice_tool_gates(call_execution, test_execution, run_test, case):
    from simulate.temporal.activities.xl import _run_tool_evaluation_standalone

    run_test.enable_tool_evaluation = case != "disabled"
    run_test.save(update_fields=["enable_tool_evaluation"])
    call_execution.tool_outputs = {}
    call_execution.call_metadata = {
        "hosted_target_provider": "retell" if case == "other_target" else "livekit"
    }
    call_execution.service_provider_call_id = "room"
    call_execution.provider_call_data = {
        "livekit": {
            "room_name": "different" if case == "wrong_room" else "room",
            "tool_calls": [] if case == "empty" else [{"name": "lookup"}],
        }
    }
    call_execution.save()
    with (
        patch("ee.agenthub.tool_eval_agent.tool_eval_agent.LLM") as model,
        patch("ee.usage.services.metering.check_usage") as usage,
    ):
        _run_tool_evaluation_standalone(call_execution, test_execution)
        usage.assert_not_called()
        model.return_value._get_completion_content.assert_not_called()
    call_execution.refresh_from_db()
    assert call_execution.tool_outputs == {}
    if case == "empty":
        assert call_execution.evaluation_data["tool_column_order"] == []
    else:
        assert "tool_column_order" not in (call_execution.evaluation_data or {})


@pytest.mark.requires_ee
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.django_db(transaction=True)
def test_livekit_prepare_failure_retries_once(
    call_execution, test_execution, run_test, legacy
):
    from asgiref.sync import async_to_sync
    from temporalio.testing import ActivityEnvironment

    from simulate.services.livekit_tool_evaluation import LiveKitToolPreparationError
    from simulate.temporal.activities.xl import run_tool_call_evaluation
    from simulate.temporal.types.activities import RunToolCallEvaluationInput
    from tfc.constants.api_calls import APICallStatusChoices

    run_test.enable_tool_evaluation = True
    run_test.save(update_fields=["enable_tool_evaluation"])
    call_execution.call_metadata = {"hosted_target_provider": "livekit"}
    call_execution.provider_call_data = {
        "livekit": {"tool_calls": [{"name": "lookup", "result": "done"}]}
    }
    call_execution.tool_outputs = {}
    call_execution.save()

    async def run_activity(call):
        return await ActivityEnvironment().run(
            run_tool_call_evaluation,
            RunToolCallEvaluationInput(call_execution_id=str(call.id)),
        )

    def evaluate(call):
        if legacy:
            TestExecutor(initialize_voice_service=False)._run_tool_evaluation(
                call, test_execution
            )
        else:
            assert async_to_sync(run_activity)(call).success

    billing = (
        "simulate.services.test_executor" if legacy else "ee.usage.utils.usage_entries"
    )
    with (
        patch("ee.agenthub.tool_eval_agent.tool_eval_agent.LLM") as model,
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=SimpleNamespace(allowed=True),
        ),
        patch(
            f"{billing}.log_and_deduct_cost_for_api_request",
            return_value=SimpleNamespace(status=APICallStatusChoices.PROCESSING.value),
        ) as charge,
        patch("ee.usage.services.emitter.emit"),
    ):
        model.return_value.model_name = "test-judge"
        model.return_value.cost = {}
        completion = model.return_value._get_completion_content
        completion.return_value = '{"result":true,"summary":"matched"}'
        with patch.object(
            TestExecution, "save", side_effect=RuntimeError("column write failed")
        ) as write:
            if legacy:
                evaluate(call_execution)
            else:
                with pytest.raises(LiveKitToolPreparationError):
                    evaluate(call_execution)
        write.assert_called_once_with(update_fields=["execution_metadata"])
        charge.assert_not_called()
        completion.assert_not_called()
        stored = CallExecution.objects.get(pk=call_execution.pk)
        assert not stored.tool_outputs
        assert not (stored.evaluation_data or {}).get("tool_column_order")
        evaluate(call_execution)
        evaluate(stored)
        charge.assert_called_once()
        assert completion.call_count == 3
    call_execution.refresh_from_db()
    test_execution.refresh_from_db()
    [column] = test_execution.execution_metadata["column_order"]
    assert call_execution.tool_outputs[column["id"]]["status"] == "completed"


@pytest.mark.requires_ee
@pytest.mark.parametrize(
    "state",
    ["orphan", "recent", "progress", "registered", "claimed", "completed", "failed"],
)
def test_livekit_prepare_only_recovers_unregistered_legacy_rows(
    call_execution, test_execution, run_test, state
):
    from django.utils import timezone

    from simulate.services.livekit_tool_evaluation import (
        livekit_tool_input,
        prepare_livekit_tools,
        store_livekit_tools,
    )
    from simulate.services.scoring_status import EVAL_PROGRESS_KEY, SCORING_JOB_TIMEOUT

    run_test.enable_tool_evaluation = True
    run_test.save(update_fields=["enable_tool_evaluation"])
    column = {"id": "old", "column_name": "lookup #1", "type": "tool_evaluation"}
    row = {
        "name": "lookup #1",
        "status": state if state in {"completed", "failed"} else "running",
    }
    if state == "claimed":
        row["claim_id"] = "active"
    if state == "registered":
        test_execution.execution_metadata = {"column_order": [column]}
        test_execution.save(update_fields=["execution_metadata"])
    call_execution.call_metadata = {"hosted_target_provider": "livekit"}
    if state == "progress":
        call_execution.call_metadata[EVAL_PROGRESS_KEY] = timezone.now().isoformat()
    call_execution.provider_call_data = {
        "livekit": {"tool_calls": [{"name": "lookup", "result": "done"}]}
    }
    call_execution.evaluation_data = {"tool_column_order": [column]}
    call_execution.tool_outputs = {"old": row}
    call_execution.save()
    if state != "recent":
        CallExecution.objects.filter(pk=call_execution.pk).update(
            updated_at=timezone.now() - 2 * SCORING_JOB_TIMEOUT
        )
    call_execution.refresh_from_db()
    prepared = livekit_tool_input(call_execution, test_execution)
    if state != "orphan":
        assert prepared is None
        return

    assert prepared is not None
    reset, messages = prepared
    assert messages[0].content == "lookup"
    call_execution.tool_outputs = {"old": dict(row)}
    assert prepare_livekit_tools(call_execution, test_execution, [column], reset)
    active = CallExecution.objects.get(pk=call_execution.pk)
    assert livekit_tool_input(active, test_execution) is None
    # A late completion with the previous claim must not replace the new worker.
    call_execution.tool_outputs = {"old": {"status": "completed"}}
    assert not store_livekit_tools(
        call_execution, expected_reset=reset, running={"old": row}
    )
    call_execution.refresh_from_db()
    assert call_execution.tool_outputs == active.tool_outputs


@pytest.mark.requires_ee
@pytest.mark.parametrize("case", ["denied", "error", "abort", "reclaimed", "reset"])
def test_livekit_incremental_tool_outputs(
    call_execution, test_execution, run_test, case, request
):
    from django.db.models.signals import pre_save

    from simulate.models import CallExecutionSnapshot
    from tfc.constants.api_calls import APICallStatusChoices

    run_test.enable_tool_evaluation = True
    run_test.save(update_fields=["enable_tool_evaluation"])
    call_execution.call_metadata = {"hosted_target_provider": "livekit"}
    call_execution.provider_call_data = {
        "livekit": {
            "tool_calls": [
                {"name": "lookup", "tool_call_id": str(i), "result": "done"}
                for i in range(3)
            ]
        }
    }
    call_execution.tool_outputs = {}
    call_execution.save()
    snapshots = []

    def interrupt_failed_write(sender, instance, update_fields, **kwargs):
        if instance.pk == call_execution.pk and "tool_outputs" in (update_fields or ()):
            pre_save.disconnect(interrupt_failed_write, sender=CallExecution)
            raise RuntimeError("failed to persist second tool")

    def bill(**kwargs):
        current = CallExecution.objects.get(pk=call_execution.pk)
        snapshots.append(current.tool_outputs)
        if len(snapshots) == 2:
            if case == "denied":
                return None
            if case == "abort":
                # Fail the per-item error write once, forcing outer cleanup.
                pre_save.connect(interrupt_failed_write, sender=CallExecution)
                request.addfinalizer(
                    lambda: pre_save.disconnect(
                        interrupt_failed_write, sender=CallExecution
                    )
                )
            if case in ("error", "abort"):
                raise RuntimeError("billing unavailable")
            if case == "reclaimed":
                current.tool_outputs = {
                    key: {**row, "claim_id": "replacement"}
                    for key, row in current.tool_outputs.items()
                }
                current.save(update_fields=["tool_outputs"])
            if case == "reset":
                CallExecutionSnapshot.objects.create(
                    call_execution=current,
                    rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
                    status=current.status,
                )
        return SimpleNamespace(status=APICallStatusChoices.PROCESSING.value)

    executor = TestExecutor(initialize_voice_service=False)
    with (
        patch("ee.agenthub.tool_eval_agent.tool_eval_agent.LLM") as model,
        patch(
            "simulate.services.test_executor.log_and_deduct_cost_for_api_request",
            side_effect=bill,
        ),
        patch("ee.usage.services.emitter.emit"),
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=SimpleNamespace(allowed=True),
        ),
    ):
        model.return_value.model_name = "test-judge"
        model.return_value.cost = {}
        model.return_value._get_completion_content.return_value = (
            '{"result":true,"summary":"matched"}'
        )
        executor._run_tool_evaluation(call_execution, test_execution)
        call_execution.refresh_from_db()
        executor._run_tool_evaluation(call_execution, test_execution)
    call_execution.refresh_from_db()
    keys = [col["id"] for col in call_execution.evaluation_data["tool_column_order"]]
    outputs = call_execution.tool_outputs
    assert snapshots[1][keys[0]]["status"] == "completed"
    assert snapshots[1][keys[1]]["claim_id"] == snapshots[0][keys[1]]["claim_id"]
    if case == "abort":
        assert len(snapshots) == 2
        assert outputs[keys[0]] == snapshots[1][keys[0]]
        assert [outputs[key]["status"] for key in keys[1:]] == ["failed", "failed"]
    elif case in ("reclaimed", "reset"):
        assert len(snapshots) == 2
        if case == "reclaimed":
            assert all(row["claim_id"] == "replacement" for row in outputs.values())
        else:
            assert outputs == snapshots[1]
    else:
        assert len(snapshots) == 3
        assert snapshots[2][keys[1]]["status"] == "failed"
        assert [outputs[key]["status"] for key in keys] == [
            "completed",
            "failed",
            "completed",
        ]
