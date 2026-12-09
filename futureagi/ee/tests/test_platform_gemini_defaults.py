"""Exercise model selection before any provider call, in fresh worker processes."""

import asyncio
import json
import os
import subprocess
import sys
from importlib import import_module
from importlib.util import find_spec
from inspect import signature
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, mock_open, patch

import pytest

from agentic_eval.core.utils.model_config import ModelConfigs, PlatformGeminiDefaults

DEFAULT = "vertex_ai/gemini-3.7-flash"
FLASH_3_8 = "vertex_ai/gemini-3.8-flash"
LITE = "vertex_ai/gemini-3.1-flash-lite"
NEXT_LITE = "vertex_ai/gemini-3.5-flash-lite"
HYDROGEN = "vertex_ai/gemini-4-hydrogen"


@pytest.mark.parametrize(
    "raw",
    [
        "42",
        "[]",
        "broken",
        '{"typo":1}',
        '{"lite":null}',
        json.dumps({"standard": LITE}),
        json.dumps({"lite": FLASH_3_8}),
        '{"standard":"gemini-3.8-flash"}',
        # Not fully configured for the general lookups, so not selectable.
        json.dumps({"standard": FLASH_3_8}),
    ],
)
def test_invalid_deployment_setting_is_rejected(raw):
    with pytest.raises(ValueError, match="FI_PLATFORM_GEMINI_DEFAULTS"):
        PlatformGeminiDefaults.parse(raw)


def test_packaged_defaults_are_the_existing_models():
    # Without an override, every routed site keeps the exact configs it used
    # before the policy existed.
    packaged = PlatformGeminiDefaults.parse(None)
    assert packaged.standard is ModelConfigs.VERTEX_GEMINI_3_7_FLASH
    assert packaged.lite is ModelConfigs.VERTEX_GEMINI_3_1_FLASH_LITE
    legacy = ModelConfigs.VERTEX_GEMINI_3_5_FLASH_LITE
    assert packaged.lite_for(legacy) is legacy


def test_tiers_are_independent_and_historical_lookups_are_unchanged():
    existing = ModelConfigs.VERTEX_GEMINI_3_5_FLASH_LITE
    standard_only = PlatformGeminiDefaults.parse(json.dumps({"standard": HYDROGEN}))
    assert standard_only.lite.model_name == LITE
    assert standard_only.lite_for(existing) is existing
    lite_only = PlatformGeminiDefaults.parse(json.dumps({"lite": NEXT_LITE}))
    assert lite_only.standard.model_name == DEFAULT
    assert lite_only.lite_for(ModelConfigs.VERTEX_GEMINI_3_1_FLASH_LITE) is existing
    pinned = PlatformGeminiDefaults.parse(json.dumps({"lite": LITE}))
    assert pinned.lite_for(existing).model_name == LITE
    for model in (DEFAULT, LITE, NEXT_LITE):
        config = ModelConfigs.get_config(model.split("/")[1])
        assert config is not None and config.model_name == model
        assert config.vertex_location == "global"
        assert config.supports_audio and config.supports_pdf
    # The general lookups, like dev's, do not know 3.8 Flash.
    for model in (FLASH_3_8, "gemini-3.8-flash"):
        assert ModelConfigs.get_config(model) is None


@pytest.mark.parametrize(
    "override,standard,lite,legacy_lite",
    [
        (None, DEFAULT, LITE, NEXT_LITE),
        # The rollback value, set explicitly, with both tiers overridden.
        ({"standard": DEFAULT, "lite": NEXT_LITE}, DEFAULT, NEXT_LITE, NEXT_LITE),
        ({"lite": LITE}, DEFAULT, LITE, LITE),
        # The documented opt-in boots every routed site.
        ({"standard": HYDROGEN}, HYDROGEN, LITE, NEXT_LITE),
    ],
)
def test_worker_starts_with_selected_defaults(override, standard, lite, legacy_lite):
    # Constructor defaults and worker settings are deliberately frozen at startup.
    # Don't reload Django apps or mutate module globals in a shared test process.
    env = {**os.environ, "DJANGO_SETTINGS_MODULE": "tfc.settings.test"}
    env.pop("FI_PLATFORM_GEMINI_DEFAULTS", None)
    if override is not None:
        env["FI_PLATFORM_GEMINI_DEFAULTS"] = json.dumps(override)
    subprocess.run(
        [
            sys.executable,
            "-m",
            "ee.tests.test_platform_gemini_defaults",
            standard,
            lite,
            legacy_lite,
        ],
        cwd=Path(__file__).resolve().parents[2],
        env=env,
        check=True,
        timeout=120,
    )


def _classification_cap(standard):
    # Short classification calls get room for LOW thinking on Gemini 4 only.
    return 2048 if standard == HYDROGEN else 400


def _check_agent_defaults(standard, lite):
    from django.conf import settings

    from ee.agenthub.scenario_graph.services import llm_factory
    from ee.agenthub.text_eval_agent.eval_text_llm import EvalTextLLM
    from ee.evals.localizer.agentcc_transport import WIRE_MODEL, MediaRegistry
    from ee.falcon_ai.llm_client import FalconLLMClient
    from tfc.temporal.agent_prompt_optimiser.eval_activities import (
        _reconstruct_evaluator,
        serialize_evaluator_config,
    )

    policy = settings.FI_PLATFORM_GEMINI_DEFAULTS
    assert policy.standard.model_name == standard
    assert policy.lite.model_name == lite
    # The general lookups answer as on dev, where 3.8 Flash is unknown, and
    # resolve the selected default to the same config.
    for model in (FLASH_3_8, "gemini-3.8-flash", "gemini/gemini-3.8-flash"):
        assert ModelConfigs.get_config(model) is None
    assert ModelConfigs.get_config(standard) is policy.standard
    assert policy.lite.max_tokens == 8100
    for module, cls in (
        ("explanation_agent.exp_agent", "ExplanationAgent"),
        ("fix_your_agent.simulation_analysis_agent", "SimulationAnalysisAgent"),
        ("prompt_improve_agent.prompt_improve", "PromptImprovementAgent"),
        ("tool_eval_agent.tool_eval_agent", "ToolEvalAgent"),
        ("synthetic_data_agent.seed_instruction_agent", "SeedInstructionAgent"),
        ("synthetic_data_agent.kb_seed_instruction_agent", "KBSeedInstructionAgent"),
    ):
        constructor = getattr(import_module(f"ee.agenthub.{module}"), cls)
        params = signature(constructor).parameters
        assert params["model_name"].default == standard, cls
        assert params["provider"].default == "vertex_ai", cls
        assert params["max_tokens"].default == 50000, cls

    injected = Mock()
    agent = EvalTextLLM(llm=injected)
    assert agent.llm is injected and agent.audio_model == standard
    with patch.object(llm_factory, "LLM") as llm:
        llm_factory.create_llm()
        llm.assert_called_once_with(
            model_name=standard,
            provider="vertex_ai",
            temperature=0.3,
            max_tokens=_classification_cap(standard),
            thinking_level="LOW",
        )
        llm.reset_mock()
        llm_factory.create_llm(max_tokens=4000)
        llm.assert_called_once_with(
            model_name=standard, provider="vertex_ai", temperature=0.3, max_tokens=4000
        )
    assert MediaRegistry().expand({"model": WIRE_MODEL})["model"] == standard
    os.environ.pop("FALCON_AI_MODEL", None)
    assert FalconLLMClient(provider="vertex_ai").model == standard
    os.environ["FALCON_AI_MODEL"] = LITE
    assert FalconLLMClient(provider="vertex_ai").model == LITE
    assert FalconLLMClient(provider="vertex_ai", model=FLASH_3_8).model == FLASH_3_8
    assert FalconLLMClient().model == "falcon_ai"

    bare = standard.removeprefix("vertex_ai/")
    serialized = serialize_evaluator_config([], [], customer_model=LITE)
    assert serialized["simulator_model"] == bare
    assert serialized["customer_model"] == LITE
    # The agent optimizer needs the optional prompt-opt extra.
    if any(find_spec(name) is None for name in ("optuna", "gepa")):
        return
    fix_agent = import_module("ee.agenthub.fix_your_agent.fix_your_agent")
    for method in (
        fix_agent.FixYourAgent.optimize,
        fix_agent.FixYourAgent.optimize_from_execution,
    ):
        assert signature(method).parameters["optimization_model"].default == standard
    with patch.object(fix_agent, "SimulationEvaluator") as evaluator:
        _reconstruct_evaluator({"simulator_model": None, "customer_model": FLASH_3_8})
        assert evaluator.call_args.kwargs["simulator_model"] == bare
        assert evaluator.call_args.kwargs["customer_model"] == FLASH_3_8


def _check_synthetic_prompts(standard, lite):
    from ee.agenthub.synthetic_data_agent import synthetic_data_agent as sda

    completed_by = []
    prepared = {
        "requirements": "a city",
        "constraints": [{"field": "city", "type": "string"}],
    }

    def make_client(*, model_name, **kwargs):
        async def complete(**kwargs):
            completed_by.append(model_name)
            return json.dumps(prepared)

        return SimpleNamespace(
            model_name=model_name, _get_completion_content_async=complete
        )

    with (
        patch.object(sda, "EmbeddingManager"),
        patch.object(sda, "SyntheticTaskManager"),
        patch.object(sda, "LLM", side_effect=make_client),
    ):
        for explicit in (None, DEFAULT, FLASH_3_8):
            completed_by.clear()
            kwargs = {"model_name": explicit} if explicit else {}
            agent = sda.SyntheticDataAgent(**kwargs)
            assert agent.llm.model_name == (explicit or standard)
            # Prepare the prompt normally, then stop before row generation.
            payload = {
                "generation_type": "prompt",
                "batch_size": 0,
                "variable_names": ["city"],
            }
            result = asyncio.run(agent._generate_and_validate_async(payload))
            assert result == {"data": [], "rows": []}
            assert completed_by == [explicit or lite]


def _assert_completion_model(factory, completion, expected):
    factory.assert_called_once()
    assert factory.call_args.kwargs["model_name"] == expected
    completion.assert_called_once()


def _assert_vertex_model(factory, completion, expected):
    # Other clients on these paths (e.g. a Bedrock default) are not Gemini
    # policy; only the Vertex client must follow the selected default.
    vertex = [
        call.kwargs["model_name"]
        for call in factory.call_args_list
        if call.kwargs.get("provider") == "vertex_ai"
    ]
    assert vertex == [expected], factory.call_args_list
    completion.assert_called()


def _check_ai_filter(expected):
    from rest_framework.test import APIRequestFactory, force_authenticate

    from model_hub.views import ai_filter

    schema = [{"field": "status"}]
    request = APIRequestFactory().post(
        "/model-hub/ai-filter/",
        {"query": "status", "schema": schema, "mode": "select_fields"},
        format="json",
    )
    force_authenticate(request, user=SimpleNamespace(is_authenticated=True))
    message = Mock(content='{"fields":["status"]}', tool_calls=[])
    with patch("agentic_eval.core.llm.llm.LLM") as llm:
        completion = llm.return_value._get_completion_with_tools
        completion.return_value = Mock(choices=[Mock(message=message)])
        response = ai_filter.AIFilterView.as_view()(request)
        assert response.data["result"] == {"fields": ["status"]}
        _assert_completion_model(llm, completion, expected)

        llm.reset_mock()
        ai_filter._run_smart_agent("status", schema, Mock())
        _assert_completion_model(llm, completion, expected)


def _check_background_sound(expected):
    from ee.voice.services import background_sound_selector as sound

    noise = {
        "id": "BG_01",
        "title": "Office",
        "description": "Busy",
        "url": "https://example.org/office",
    }
    sounds_file = mock_open(read_data=json.dumps([noise]))
    with (
        patch.object(sound, "open", sounds_file, create=True),
        patch.object(sound, "LLM") as llm,
    ):
        completion = llm.return_value.call_llm
        completion.return_value = "SELECTED: BG_01"
        assert sound.select_background_sound("At work")["id"] == "BG_01"
        _assert_completion_model(llm, completion, expected.removeprefix("vertex_ai/"))


def _check_temporal_intent_proposals(expected):
    from ee.agenthub.scenario_graph import enhanced_scenarios_agent, graph_generator
    from simulate.models import AgentDefinition, Scenarios
    from simulate.models.scenario_graph import ScenarioGraph
    from tfc.temporal.simulate import activities

    branches = [{"start_node": "start", "end_node": "end"}]
    intent = {"use_case_id": "booking", "user_intent": "book a visit"}
    scenario = Mock()
    scenario.organization.id = ""  # No billing event for this fixture.
    graph = Mock(id="graph", organization=scenario.organization)
    agent = SimpleNamespace(description="booking")
    with (
        patch.object(Scenarios.objects, "get", return_value=scenario),
        patch.object(AgentDefinition.no_workspace_objects, "get", return_value=agent),
        patch.object(ScenarioGraph.objects, "get", return_value=graph),
        patch("ee.usage.services.metering.check_usage") as check_usage,
        patch("django.core.cache.cache") as cache,
        patch.object(graph_generator, "ConversationGraphGenerator") as generator,
        patch.object(enhanced_scenarios_agent, "EnhancedScenariosAgent") as enhanced,
        patch("agentic_eval.core.llm.llm.LLM") as llm,
    ):
        check_usage.return_value.allowed = True
        generator.return_value.generate_graph.return_value = graph
        generator.return_value.get_branches.return_value = branches
        enhanced.return_value.run.return_value = (scenario, None)
        cache.get.return_value = None
        completion = llm.return_value._get_completion_content
        completion.return_value = json.dumps([intent])

        # Legacy graph creation and the split activity each select their own LLM.
        result = activities._create_graph_scenario_sync(
            "scenario", {"agent_definition_id": "agent", "generate_graph": True}
        )
        assert result["status"] == "COMPLETED", result
        intents = enhanced.return_value.run.call_args.kwargs["intent_dict"]
        assert intents == {"booking": "book a visit"}
        _assert_vertex_model(llm, completion, expected)

        llm.reset_mock()
        result = activities._extract_intents_sync("graph", vars(agent), {})
        assert result["intent_dict"] == {"booking": "book a visit"}
        _assert_vertex_model(llm, completion, expected)


def _check_chat_and_authoring(standard):
    from simulate.services import harness_fit
    from simulate.services import hosted_harness_gateway as gateway
    from simulate.services.futureagi_chat import service
    from simulate.services.types.chat import CreateAssistantInput

    with (
        patch("accounts.models.Organization.objects.get"),
        patch.object(service.ChatSimulatorAssistant.objects, "create") as create,
    ):
        create.return_value.id = "assistant"
        for explicit in (None, FLASH_3_8, LITE):
            create.return_value.model = explicit or standard
            result = service.FutureAGIChatService().create_assistant(
                CreateAssistantInput(
                    name="Assistant", system_prompt="Hello", model=explicit
                )
            )
            assert result.success
            assert create.call_args.kwargs["model"] == (explicit or standard)

    for name in (
        "ALK_HARNESS_MODEL",
        "ALK_HOSTED_AGENTCC_MODEL",
        "ALK_HARNESS",
        "SIMULATOR_STT_PROVIDER",
        "SIMULATOR_TTS_PROVIDER",
    ):
        os.environ.pop(name, None)
    os.environ["SIMULATOR_LLM_MODEL"] = LITE
    endpoint = ("https://gateway.invalid", "test")
    with (
        patch.object(gateway, "platform_model_gateway", return_value=endpoint),
        patch.object(harness_fit, "platform_model_gateway", return_value=endpoint),
        patch.object(harness_fit, "_post") as post,
    ):
        post.return_value.status_code = 200
        post.return_value.json.return_value = {
            "choices": [{"message": {"content": "{}"}}]
        }
        for name, expected in (
            (None, standard),
            ("ALK_HOSTED_AGENTCC_MODEL", LITE),
            ("ALK_HARNESS_MODEL", FLASH_3_8),
        ):
            if name:
                os.environ[name] = expected
            values = gateway._platform_simulator_material()
            assert values["ALK_HARNESS_MODEL"] == expected
            assert values["SIMULATOR_LLM_MODEL"] == LITE
            harness_fit._ask_model("test", {})
            assert post.call_args.kwargs["json"]["model"] == expected


def _check_inference_routes(standard):
    from agentic_eval.core.llm import llm as inference
    from ee.agenthub.deterministic_agent import deterministic_agent as deterministic
    from ee.agenthub.scenario_graph import enhanced_scenarios_agent as graph
    from ee.evals.localizer import error_localizer
    from model_hub.views.develop_optimiser import DevelopOptimizer

    with patch.object(deterministic, "LLM") as llm:
        deterministic.DeterministicAgent()
        assert llm.call_args.kwargs["model_name"] == standard
        deterministic.DeterministicAgent(model_name=LITE)
        assert llm.call_args.kwargs["model_name"] == LITE
    with (
        patch.object(graph, "ConversationGraphGenerator"),
        patch.object(graph, "LLM") as llm,
    ):
        agent = graph.EnhancedScenariosAgent(agent_definition=Mock())
        agent._create_thread_local_llm()
        assert llm.call_args.kwargs["model_name"] == standard
        assert llm.call_args.kwargs["max_tokens"] == _classification_cap(standard)
        assert llm.call_args.kwargs["thinking_level"] == "LOW"
    with patch.object(error_localizer, "LLM") as llm:
        localizer = error_localizer.ErrorLocalizer(
            None, None, None, None, None, None, None
        )
        assert localizer._llm is llm.return_value
        assert llm.call_args.kwargs["model_name"] == standard

    # The stored optimizer policy is explicit, including when its model ID
    # happens to match today's platform default. Build its real outbound payload.
    optimizer = Mock(model_config={"model_name": FLASH_3_8, "max_tokens": 60_000})
    # An earlier check may have imported the optimizer while LLM was patched;
    # bind the real class so this builds the real outbound payload.
    with (
        patch("model_hub.views.develop_optimiser.LLM", inference.LLM),
        patch.object(inference.LLM, "_init_client"),
    ):
        pinned = DevelopOptimizer._create_llm_client(optimizer)
    assert isinstance(pinned, inference.LLM)
    request = pinned._prepare_completion_payload([], response_format=None)
    assert request["model"] == FLASH_3_8 and request["max_tokens"] == 60_000

    response = Mock(choices=[Mock(message=Mock(content="ok"))])
    client, payload = Mock(), {"max_tokens": 67}
    with (
        patch.object(inference.litellm, "completion", return_value=response) as sync,
        patch.object(
            inference.litellm, "acompletion", AsyncMock(return_value=response)
        ) as async_call,
    ):
        assert inference.LLM._handle_final_fallback(client, [], payload) == "ok"
        fallback = inference.LLM._handle_final_fallback_async(client, [], payload)
        assert asyncio.run(fallback) == "ok"
        for call in (sync, async_call):
            assert call.call_args.kwargs["model"] == standard
            assert call.call_args.kwargs["max_tokens"] == 67
            assert call.call_args.kwargs["vertex_location"] == "global"


if __name__ == "__main__":
    import django

    django.setup()
    standard, lite, legacy_lite = sys.argv[1:]
    _check_agent_defaults(standard, lite)
    _check_synthetic_prompts(standard, lite)
    _check_ai_filter(legacy_lite)
    _check_background_sound(legacy_lite)
    _check_temporal_intent_proposals(legacy_lite)
    _check_chat_and_authoring(standard)
    _check_inference_routes(standard)
