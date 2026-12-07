"""Model lookups for ids that already existed answer exactly as they did on dev.

The expected values below were read from origin/dev's model_config.py
(74c1f11e61) and are written out literally, so the tests compare against dev,
not against this branch. The platform table configures 3.8 Flash for route
pins, but dev's tables do not list it: every general lookup must still treat it as
unknown, so a customer's 3.8 request keeps dev's location, provider routing
and evaluator fallback. Only Gemini 4 ids are new to the lookups.

Imports only symbols that exist without the lookup fix, so on that code these
tests fail on their assertions.
"""

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agentic_eval.core.llm import llm as llm_module
from agentic_eval.core.llm.llm import LLM
from agentic_eval.core.utils.model_config import ModelConfigs

# model id -> (provider, temperature, max_tokens, vertex_location, audio, pdf)
DEV_GEMINI = {
    "vertex_ai/gemini-2.5-pro": ("vertex_ai", 0.2, 50000, None, True, True),
    "vertex_ai/gemini-2.5-flash": ("vertex_ai", 0.2, 50000, None, False, False),
    "vertex_ai/gemini-2.5-flash-lite": ("vertex_ai", 0.2, 16000, None, False, False),
    "vertex_ai/gemini-3-flash-preview": ("vertex_ai", 0.2, 50000, "global", True, True),
    "vertex_ai/gemini-3-pro-preview": ("vertex_ai", 0.2, 50000, None, True, True),
    "vertex_ai/gemini-3.5-flash": ("vertex_ai", 0.2, 8100, "global", False, False),
    "vertex_ai/gemini-3.6-flash": ("vertex_ai", 0.2, 8100, "global", False, False),
    "vertex_ai/gemini-3.1-flash-lite": ("vertex_ai", 0.2, 8100, "global", True, True),
    "vertex_ai/gemini-3.5-flash-lite": ("vertex_ai", 0.2, 8100, "global", True, True),
    "vertex_ai/gemini-3.7-flash": ("vertex_ai", 0.2, 50000, "global", True, True),
}
UNKNOWN = (None, None, None, None, False, False)
# Ids dev's tables do not resolve. The gemini-4-argon ids are in the AgentCC
# gateway's price table on dev; the Python lookups never knew them.
DEV_UNKNOWN = (
    "vertex_ai/gemini-3.8-flash",
    "gemini-3.8-flash",
    "gemini/gemini-3.8-flash",
    "vertex_ai/gemini-4-argon",
    "gemini-4-argon",
    "gemini/gemini-4-argon",
)
FLASH_3_8 = ("vertex_ai/gemini-3.8-flash", "gemini-3.8-flash")
MESSAGES = [{"role": "user", "content": "Is 2 + 2 equal to 4?"}]


def _lookups(model):
    return (
        ModelConfigs.get_provider(model),
        ModelConfigs.get_temperature(model),
        ModelConfigs.get_max_tokens(model),
        ModelConfigs.get_vertex_location(model),
        ModelConfigs.supports_audio(model),
        ModelConfigs.supports_pdf(model),
    )


def _dev_cases():
    for model, expected in DEV_GEMINI.items():
        yield model, model, expected
        yield model.removeprefix("vertex_ai/"), model, expected
    # Dev's suffix match maps another provider's 3.7 id to the Vertex config.
    flash = "vertex_ai/gemini-3.7-flash"
    yield "gemini/gemini-3.7-flash", flash, DEV_GEMINI[flash]
    for model in DEV_UNKNOWN:
        yield model, None, UNKNOWN


@pytest.mark.unit
@pytest.mark.parametrize("model,config_name,expected", list(_dev_cases()))
def test_lookups_match_dev(model, config_name, expected):
    config = ModelConfigs.get_config(model)
    assert (config.model_name if config else None) == config_name
    assert _lookups(model) == expected
    assert ModelConfigs.is_turing(model) is False
    assert ModelConfigs.is_protect(model) is False


@pytest.mark.unit
def test_gemini_4_hydrogen_is_the_only_new_platform_id():
    for model in ("vertex_ai/gemini-4-hydrogen", "gemini-4-hydrogen"):
        config = ModelConfigs.get_config(model)
        assert config is not None
        assert config.model_name == "vertex_ai/gemini-4-hydrogen"
        assert _lookups(model) == ("vertex_ai", 0.2, 65536, "global", True, True)
    assert ModelConfigs.get_config("gemini/gemini-4-hydrogen") is None


# --- 3.8 Flash through the callers of those lookups -------------------------


@pytest.fixture
def offline(monkeypatch):
    monkeypatch.setattr(llm_module, "log_to_clickhouse", lambda data: None)
    monkeypatch.setattr(LLM, "_init_client", lambda self, api_key: None)


@pytest.mark.unit
@pytest.mark.parametrize("model", FLASH_3_8)
@pytest.mark.parametrize("provider", ["vertex_ai", None])
def test_payload_for_3_8_flash_is_dev_payload(offline, model, provider):
    # A small max_tokens stays below any price-map ceiling, so the payload does
    # not depend on which LiteLLM map is loaded.
    llm = LLM(provider=provider, model_name=model, temperature=0.2, max_tokens=1000)
    payload = llm._prepare_completion_payload(MESSAGES, None)
    expected = {
        "messages": MESSAGES,
        "temperature": 0.2,
        "max_tokens": 1000,
        "model": model,
    }
    if provider == "vertex_ai":
        expected["max_output_tokens"] = 1000
    # No vertex_location: LiteLLM keeps VERTEXAI_LOCATION or its default, as
    # on dev, including for a customer's service-account key.
    assert payload == expected


@pytest.mark.unit
def test_payload_for_hydrogen_still_targets_global(offline):
    llm = LLM(
        provider="vertex_ai",
        model_name="vertex_ai/gemini-4-hydrogen",
        temperature=0.2,
        max_tokens=1000,
    )
    payload = llm._prepare_completion_payload(MESSAGES, None)
    assert payload["vertex_location"] == "global"


@pytest.mark.unit
@pytest.mark.parametrize("model", FLASH_3_8)
def test_chat_simulator_routes_3_8_flash_as_on_dev(model):
    from simulate.services.futureagi_chat import llm_client

    message = SimpleNamespace(content="Where is my refund?", tool_calls=None)
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=message)],
        usage=SimpleNamespace(prompt_tokens=3, completion_tokens=1, total_tokens=4),
        model=model,
    )
    with patch.object(llm_client, "LLM") as llm:
        llm.return_value._get_completion_with_tools.return_value = response
        result = llm_client.generate_simulator_response(
            messages=[{"role": "user", "content": "I need help with my order."}],
            system_prompt="You are a customer.",
            model=model,
            temperature=0.9,
            max_tokens=800,
        )
    assert result["content"] == "Where is my refund?"
    # Dev has no config for 3.8, so the LLM gets no provider.
    llm.assert_called_once_with(
        provider=None, model_name=model, temperature=0.9, max_tokens=800
    )


@pytest.mark.unit
@pytest.mark.parametrize("model", FLASH_3_8)
def test_deterministic_evaluator_falls_back_to_turing_large_as_on_dev(model):
    from ee.evals.futureagi.eval_deterministic.evaluator import (
        DeterministicEvaluator,
    )

    base = DeterministicEvaluator.__mro__[1]
    sent = {}

    def record(self, **kwargs):
        sent.update(kwargs)

    with patch.object(base, "__init__", record):
        evaluator = DeterministicEvaluator(
            model=model, rule_prompt="Test", choices=["yes", "no"]
        )
    assert evaluator.config_obj is ModelConfigs.TURING_LARGE
    assert sent["model_name"] == "turing_large"
    assert sent["provider"] == "turing"
    assert sent["max_tokens"] == 50000


# --- Gemini 4 models the policy does not register (Argon) --------------------

ARGON = "vertex_ai/gemini-4-argon"
TOOLS = [
    {
        "type": "function",
        "function": {"name": "lookup_order", "parameters": {"type": "object"}},
    }
]


def _without_policy(monkeypatch):
    """Every Gemini 4 hook in the call paths switched off, as on dev."""
    from agentic_eval.core.llm import gemini4_policy
    from ee.agent_opt.generators import litellm_generator

    def identity(kwargs, **_):
        return kwargs

    for module in (gemini4_policy, litellm_generator):
        monkeypatch.setattr(module, "apply_gemini4_policy", identity)
        monkeypatch.setattr(module, "is_gemini4", lambda model: False)
    monkeypatch.setattr(
        gemini4_policy, "gateway_reasoning_effort", lambda *a, **k: None
    )


def _argon_requests():
    from ee.agent_opt.generators.litellm_generator import LiteLLMGenerator
    from ee.tests.agentic_eval.tests.vertex_wire import capture_vertex

    llm = LLM(provider="vertex_ai", model_name=ARGON, temperature=0.2, max_tokens=1000)
    with capture_vertex() as wire:
        llm._get_completion_content(MESSAGES)
        llm._get_completion_with_tools(MESSAGES, TOOLS)
        llm.call_llm(MESSAGES, provider="vertex_ai")
        LiteLLMGenerator(ARGON, "{q}").generate(
            {"q": "hi"}, frequency_penalty=0.3, presence_penalty=0.2
        )
    return [(r["url"], r["body"]) for r in wire.generate]


def _config(body):
    return body.get("generationConfig") or body.get("generation_config") or {}


@pytest.mark.unit
def test_argon_requests_are_sent_as_on_dev(offline, monkeypatch):
    monkeypatch.setattr(llm_module, "RETRY_DELAY", 0)
    monkeypatch.delenv("VERTEXAI_LOCATION", raising=False)
    monkeypatch.setattr(
        "ee.usage.services.gateway_llm_client.get_gateway_client", lambda: None
    )
    sent = _argon_requests()
    assert len(sent) == 4
    for url, body in sent:
        # Argon itself, on LiteLLM's default location, with no level injected.
        assert "/models/gemini-4-argon:" in url, url
        assert "/locations/global/" not in url, url
        assert "thinkingConfig" not in _config(body), body
        assert "thinking_config" not in _config(body), body
    penalties = _config(sent[-1][1])
    assert penalties.get("frequency_penalty", penalties.get("frequencyPenalty")) == 0.3
    assert penalties.get("presence_penalty", penalties.get("presencePenalty")) == 0.2

    _without_policy(monkeypatch)
    assert json.dumps(sent, sort_keys=True) == json.dumps(
        _argon_requests(), sort_keys=True
    )


@pytest.mark.unit
def test_argon_gateway_requests_get_no_reasoning_effort(offline, monkeypatch):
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
    monkeypatch.setattr(
        "ee.usage.services.gateway_llm_client.get_gateway_client", lambda: gateway
    )

    def calls():
        sent.clear()
        llm = LLM(
            provider="vertex_ai", model_name=ARGON, temperature=0.2, max_tokens=1000
        )
        llm._gateway_client = gateway
        assert llm._get_completion_content(MESSAGES, thinking_budget=200) == "ok"
        assert llm.call_llm(MESSAGES, provider="vertex_ai") == "ok"
        return json.dumps(sent, sort_keys=True, default=str)

    with_policy = calls()
    assert len(sent) == 2
    for kwargs in sent:
        assert kwargs["model"] == ARGON
        assert "reasoning_effort" not in kwargs
    _without_policy(monkeypatch)
    assert with_policy == calls()
