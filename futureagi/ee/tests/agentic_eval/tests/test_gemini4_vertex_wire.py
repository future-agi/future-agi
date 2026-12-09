"""What reaches Vertex for Gemini 4 Hydrogen through our own call paths.

Each test drives a real call path (LLM, call_llm, the final fallbacks, the
agent-optimizer generator, the seed-instruction agent, the chat simulator)
through LiteLLM's real request builder and captures the outgoing Vertex HTTP
request. Only LiteLLM's HTTP post and the Google access-token lookup are faked.

These tests import no symbol added for Gemini 4 support, so on code without
it they fail on their own assertions.
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest

from agentic_eval.core.llm import llm as llm_module
from agentic_eval.core.llm.llm import LLM
from agentic_eval.core.utils.model_config import PlatformGeminiDefaults
from ee.tests.agentic_eval.tests.vertex_wire import (
    FLASH_3_7,
    HYDROGEN,
    SYSTEM_TEXT,
    assert_gemini4_request,
    assert_system_instruction,
    capture_vertex,
    generation_config,
)

MESSAGES = [
    {"role": "system", "content": SYSTEM_TEXT},
    {"role": "user", "content": "Is 2 + 2 equal to 4?"},
]
SCHEMA = {
    "type": "object",
    "properties": {"verdict": {"type": "string"}},
    "required": ["verdict"],
}
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "lookup_order",
            "description": "Find an order.",
            "parameters": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
                "required": ["order_id"],
            },
        },
    }
]


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    # No ClickHouse usage log, no retry sleeps, no platform gateway client.
    monkeypatch.setattr(llm_module, "log_to_clickhouse", lambda data: None)
    monkeypatch.setattr(llm_module, "RETRY_DELAY", 0)
    monkeypatch.setattr(LLM, "_init_client", lambda self, api_key: None)


def _llm(model=HYDROGEN, **kwargs):
    kwargs.setdefault("max_tokens", 50000)
    return LLM(provider="vertex_ai", model_name=model, temperature=0.2, **kwargs)


def _hydrogen_standard(monkeypatch):
    policy = PlatformGeminiDefaults.parse(json.dumps({"standard": HYDROGEN}))
    monkeypatch.setattr(llm_module, "PLATFORM_GEMINI", policy)


@pytest.mark.unit
def test_plain_call_sends_a_thinking_level_and_system_instruction():
    with capture_vertex() as wire:
        assert _llm()._get_completion_content(MESSAGES) == "ok"
    request = wire.last
    assert_gemini4_request(request)
    assert_system_instruction(request)
    assert generation_config(request["body"]).get("max_output_tokens") == 50000


@pytest.mark.unit
def test_bare_model_id_reaches_the_global_endpoint():
    # Some sites name the model without its provider prefix.
    with capture_vertex() as wire:
        assert _llm("gemini-4-hydrogen")._get_completion_content(MESSAGES) == "ok"
    assert_gemini4_request(wire.last)
    assert_system_instruction(wire.last)


@pytest.mark.unit
def test_structured_output_keeps_the_schema():
    response_format = {
        "type": "json_schema",
        "json_schema": {"name": "verdict", "schema": SCHEMA},
    }
    with capture_vertex('{"verdict": "yes"}') as wire:
        content = _llm()._get_completion_content(
            MESSAGES, response_format=response_format
        )
    assert json.loads(content) == {"verdict": "yes"}
    request = wire.last
    assert_gemini4_request(request)
    config = generation_config(request["body"])
    schema = next(
        config[key]
        for key in (
            "response_json_schema",
            "responseJsonSchema",
            "response_schema",
            "responseSchema",
        )
        if key in config
    )
    assert "verdict" in json.dumps(schema)


@pytest.mark.unit
def test_tool_calls_send_function_declarations():
    with capture_vertex() as wire:
        response = _llm()._get_completion_with_tools(MESSAGES, TOOLS)
    assert response.choices[0].message.content == "ok"
    request = wire.last
    assert_gemini4_request(request)
    assert_system_instruction(request)
    tools = json.dumps(request["body"].get("tools"))
    assert "lookup_order" in tools
    assert "function_declarations" in tools or "functionDeclarations" in tools


@pytest.mark.unit
@pytest.mark.parametrize(
    "kwargs,level",
    [
        ({"reasoning_effort": "minimal"}, "LOW"),
        ({"reasoning_effort": "high"}, "HIGH"),
        ({"thinking_budget": 200}, "LOW"),
        ({"thinking_budget": 4096}, "MEDIUM"),
        ({"disable_thinking": True}, "LOW"),
    ],
)
def test_reasoning_options_become_a_level(kwargs, level):
    with capture_vertex() as wire:
        _llm()._get_completion_content(MESSAGES, **kwargs)
    assert_gemini4_request(wire.last, level=level)


@pytest.mark.unit
def test_seed_instruction_agent_budget_and_disabled_thinking_become_low():
    from ee.agenthub.synthetic_data_agent.seed_instruction_agent import (
        SeedInstructionAgent,
    )

    agent = SeedInstructionAgent(model_name=HYDROGEN)
    with capture_vertex('{"confidence": {"qa": 0.9}}') as wire:
        # disable_thinking=True
        assert asyncio.run(agent._classify_task("Q: 2+2? A: 4")) == ["qa"]
        # thinking_budget=200, one call per inferred requirement
        frame = pd.DataFrame({"question": ["2+2?"], "answer": ["4"]})
        inferred = asyncio.run(agent._infer_requirements(frame, {}))
    assert set(inferred) == {"Dataset Description", "Objective", "patterns"}
    assert len(wire.generate) == 4
    for request in wire.generate:
        assert_gemini4_request(request, level="LOW")


@pytest.mark.unit
@pytest.mark.parametrize("mode", ["sync", "async"])
def test_final_fallback_to_hydrogen_sends_only_accepted_fields(monkeypatch, mode):
    # The primary model failed; the fallback carries over the caller's options.
    _hydrogen_standard(monkeypatch)
    llm = _llm(FLASH_3_7, max_tokens=8100)
    payload = {
        "model": FLASH_3_7,
        "messages": MESSAGES,
        "temperature": 0.7,
        "max_tokens": 8100,
        "reasoning_effort": "minimal",
        "frequency_penalty": 0.2,
        "presence_penalty": 0.1,
        "n": 1,
        "thinking": {"type": "enabled", "budget_tokens": 200},
    }
    with capture_vertex() as wire:
        if mode == "sync":
            content = llm._handle_final_fallback(MESSAGES, payload)
        else:
            content = asyncio.run(llm._handle_final_fallback_async(MESSAGES, payload))
    assert content == "ok"
    request = wire.last
    assert HYDROGEN.split("/")[1] in request["url"]
    assert_gemini4_request(request, level="LOW")
    assert_system_instruction(request)


@pytest.mark.unit
def test_fallback_from_hydrogen_to_another_model_drops_its_thinking_level():
    llm = _llm()
    payload = llm._prepare_completion_payload(MESSAGES, None)
    assert payload["thinkingConfig"]["thinkingLevel"].upper() == "MEDIUM"
    with capture_vertex() as wire:
        assert llm._handle_final_fallback(MESSAGES, payload) == "ok"
    request = wire.last
    assert "gemini-3.7-flash" in request["url"]
    assert "thinkingConfig" not in generation_config(request["body"])


@pytest.mark.unit
def test_call_llm_uses_the_global_endpoint():
    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=None,
        ),
        capture_vertex() as wire,
    ):
        assert _llm().call_llm(MESSAGES, provider="vertex_ai") == "ok"
    assert_gemini4_request(wire.last)
    assert_system_instruction(wire.last)


@pytest.mark.unit
def test_agent_optimizer_generator():
    from ee.agent_opt.generators.litellm_generator import LiteLLMGenerator

    generator = LiteLLMGenerator(HYDROGEN, "Answer briefly: {question}")
    with capture_vertex() as wire:
        out = generator.generate(
            {"question": "2+2?"},
            temperature=0.2,
            frequency_penalty=0.3,
            reasoning_effort="minimal",
        )
    assert out == "ok"
    assert_gemini4_request(wire.last, level="LOW")


@pytest.mark.unit
def test_chat_simulator_never_sends_a_trailing_model_turn_or_cached_content():
    from simulate.services.futureagi_chat.llm_client import (
        generate_simulator_response,
    )

    # Long enough for LiteLLM to try explicit context caching on its own.
    persona = SYSTEM_TEXT + " You are a customer with a billing question." * 300
    with capture_vertex("Where is my refund?") as wire:
        result = generate_simulator_response(
            # The agent's last reply was a tool call only, so the history ends
            # on the persona's own line.
            messages=[{"role": "user", "content": "I need help with my order."}],
            system_prompt=persona,
            model=HYDROGEN,
            temperature=0.9,
            max_tokens=800,
        )
    assert result["content"] == "Where is my refund?"
    assert all("cachedContents" not in r["url"] for r in wire.requests)
    request = wire.last
    assert_gemini4_request(request)
    assert_system_instruction(request)
    last_turn = json.dumps(request["body"]["contents"][-1])
    assert "Continue as the customer" in last_turn


@pytest.mark.unit
def test_gateway_route_forwards_the_level_for_gemini_4_only():
    sent = []

    def create(**kwargs):
        sent.append(kwargs)
        message = SimpleNamespace(content="ok", tool_calls=None)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=message, finish_reason="stop")],
            usage=None,
        )

    gateway = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )
    for model, kwargs in (
        (HYDROGEN, {}),
        (HYDROGEN, {"thinking_budget": 200}),
        (FLASH_3_7, {"thinking_budget": 200}),
    ):
        llm = _llm(model)
        llm._gateway_client = gateway
        assert llm._get_completion_content(MESSAGES, **kwargs) == "ok"
    hydrogen, budget, flash = sent
    assert hydrogen["reasoning_effort"] == "medium"
    assert budget["reasoning_effort"] == "low"
    # Customer-picked and other platform models get no injected level.
    assert "reasoning_effort" not in flash
    for kwargs in sent:
        assert "thinking_budget" not in json.dumps(kwargs, default=str)


# --- Vertex location on the two direct LiteLLM paths -------------------------

# Shaped like a saved service account; not a real key and not PEM-encoded.
SERVICE_ACCOUNT = {
    "type": "service_account",
    "project_id": "customer-project",
    "client_email": "runner@customer-project.iam.gserviceaccount.com",
    "private_key": "<synthetic> PRIVATE KEY x",
}


@pytest.fixture
def litellm_calls(monkeypatch):
    import litellm

    calls = []

    def completion(**kwargs):
        calls.append(kwargs)
        message = SimpleNamespace(content="ok", tool_calls=None)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=message, finish_reason="stop")],
            usage=None,
        )

    monkeypatch.setattr(litellm, "completion", completion)
    monkeypatch.setattr(
        "ee.usage.services.gateway_llm_client.get_gateway_client", lambda: None
    )
    return calls


@pytest.mark.unit
@pytest.mark.parametrize(
    "model,platform_location", [(FLASH_3_7, None), (HYDROGEN, "global")]
)
def test_call_llm_injects_a_location_only_for_gemini_4_platform_calls(
    litellm_calls, model, platform_location
):
    # 3.x keeps the deployment's location (VERTEXAI_LOCATION or LiteLLM's
    # default), exactly as before; only Gemini 4 needs one of its own.
    assert _llm(model).call_llm(MESSAGES, provider="vertex_ai") == "ok"
    customer_llm = _llm(model, api_key=SERVICE_ACCOUNT)
    assert customer_llm.call_llm(MESSAGES, provider="vertex_ai") == "ok"
    platform, customer = litellm_calls
    assert platform.get("vertex_location") == platform_location
    assert "vertex_credentials" not in platform
    assert "vertex_location" not in customer
    assert "vertex_credentials" in customer


@pytest.mark.unit
@pytest.mark.parametrize(
    "model,platform_location", [(FLASH_3_7, None), (HYDROGEN, "global")]
)
def test_generator_injects_a_location_only_for_gemini_4_platform_calls(
    litellm_calls, model, platform_location
):
    from ee.agent_opt.generators.litellm_generator import LiteLLMGenerator

    generator = LiteLLMGenerator(model, "{q}")
    generator.generate({"q": "hi"})
    generator.generate(
        {"q": "hi"}, api_key=SERVICE_ACCOUNT, api_key_provider="vertex_ai"
    )
    generator.generate({"q": "hi"}, vertex_location="eu")
    platform, customer, explicit = litellm_calls
    assert platform.get("vertex_location") == platform_location
    assert "vertex_credentials" not in platform
    assert "vertex_location" not in customer
    assert customer["custom_llm_provider"] == "vertex_ai"
    credentials = json.loads(customer["vertex_credentials"])
    assert credentials["project_id"] == SERVICE_ACCOUNT["project_id"]
    assert explicit["vertex_location"] == "eu"


@pytest.mark.unit
@pytest.mark.parametrize(
    "api_key,provider,sent_model,level",
    [
        # A Gemini API (AI Studio) key, saved as a string or as a config.
        ("customer-key", "gemini", "gemini-4-hydrogen", "MEDIUM"),
        ({"key": "customer-key"}, "gemini", "gemini-4-hydrogen", "MEDIUM"),
        # An OpenAI-compatible endpoint's model id is opaque: no Gemini rules.
        ("customer-key", "openai", "openai/gemini-4-hydrogen", None),
    ],
)
def test_saved_key_keeps_its_provider_for_a_bare_gemini_4_id(
    litellm_calls, api_key, provider, sent_model, level
):
    # The bare id is only routed to Vertex AI for the platform's own calls;
    # rewriting it here would be refused as a provider mismatch.
    llm = _llm("gemini-4-hydrogen", api_key=api_key)
    assert llm.call_llm(MESSAGES, provider=provider) == "ok"
    (sent,) = litellm_calls
    assert sent["model"] == sent_model
    if provider != "openai":
        assert sent["custom_llm_provider"] == provider
    thinking = sent.get("thinkingConfig")
    assert (thinking["thinkingLevel"].upper() if thinking else None) == level
    assert "vertex_location" not in sent and "vertex_credentials" not in sent


@pytest.mark.unit
def test_generator_sends_a_saved_string_key_on_its_own_route(litellm_calls):
    from ee.agent_opt.generators.litellm_generator import LiteLLMGenerator

    LiteLLMGenerator("gemini-4-hydrogen", "{q}").generate(
        {"q": "hi"}, api_key="customer-key", api_key_provider="gemini"
    )
    (sent,) = litellm_calls
    assert sent["api_key"] == "customer-key"
    assert sent["model"] == "gemini-4-hydrogen"
    assert sent["custom_llm_provider"] == "gemini"
    assert "vertex_location" not in sent and "vertex_credentials" not in sent
