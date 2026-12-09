"""The Gemini 4 request policy, its LiteLLM registration, and its controls."""

import asyncio
import copy
import json
import os
import subprocess
import sys
from pathlib import Path

import litellm
import pytest

from agentic_eval.core.llm import gemini4_policy as policy
from agentic_eval.core.llm import llm as llm_module
from agentic_eval.core.llm.gemini4_policy import (
    Gemini4RequestError,
    apply_gemini4_policy,
    classification_max_tokens,
    gateway_reasoning_effort,
    is_gemini4,
)
from agentic_eval.core.llm.llm import LLM
from agentic_eval.core.utils import model_config
from agentic_eval.core.utils.model_config import ModelConfigs
from ee.tests.agentic_eval.tests.vertex_wire import (
    FLASH_3_7,
    HYDROGEN,
    SYSTEM_TEXT,
    capture_vertex,
)

MESSAGES = [
    {"role": "system", "content": SYSTEM_TEXT},
    {"role": "user", "content": "Is 2 + 2 equal to 4?"},
]


def _level(request):
    return request["thinkingConfig"]["thinkingLevel"].upper()


def _request(**kwargs):
    return {"model": HYDROGEN, "messages": MESSAGES, **kwargs}


@pytest.mark.unit
@pytest.mark.parametrize(
    "model,expected",
    [
        ("vertex_ai/gemini-4-hydrogen", True),
        ("gemini/gemini-4-hydrogen", True),
        ("gemini-4-hydrogen", True),
        ("Vertex_AI/Gemini-4-Hydrogen", True),
        # Gemini 4 models not registered here keep dev's handling.
        ("vertex_ai/gemini-4-argon", False),
        ("gemini/gemini-4-argon", False),
        ("gemini-4-argon", False),
        ("vertex_ai/gemini-4-argon-cyber-permissive", False),
        ("vertex_ai/gemini-3.7-flash", False),
        ("gemini-3.8-flash", False),
        ("openrouter/google/gemini-4-hydrogen", False),
        ("gpt-4o", False),
        (None, False),
    ],
)
def test_only_gemini_4_ids_match(model, expected):
    assert is_gemini4(model) is expected


@pytest.mark.unit
@pytest.mark.parametrize(
    "model",
    [
        FLASH_3_7,
        "vertex_ai/gemini-3.8-flash",
        "gemini-3.5-flash-lite",
        "gpt-4o",
        "openrouter/google/gemini-4-hydrogen",
        "vertex_ai/gemini-4-argon",
        "gemini/gemini-4-argon",
        "gemini-4-argon",
    ],
)
def test_other_models_are_returned_unchanged(model):
    request = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": [
                    {
                        "type": "text",
                        "text": "x",
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
            },
            {"role": "assistant", "content": "prefill"},
        ],
        "reasoning_effort": "minimal",
        "thinking": {"type": "enabled", "budget_tokens": 200},
        "frequency_penalty": 0.1,
        "presence_penalty": 0.1,
        "top_k": 3,
        "n": 3,
        "max_tokens": 200_000,
        "cached_content": "cachedContents/1",
    }
    before = copy.deepcopy(request)
    assert apply_gemini4_policy(request, thinking_level="LOW") is request
    assert request == before


@pytest.mark.unit
@pytest.mark.parametrize(
    "kwargs,thinking_level,level",
    [
        ({}, None, "MEDIUM"),
        ({}, "LOW", "LOW"),
        ({}, "high", "HIGH"),
        ({}, "MINIMAL", "LOW"),
        ({"reasoning_effort": "minimal"}, None, "LOW"),
        ({"reasoning_effort": "none"}, None, "LOW"),
        ({"reasoning_effort": "disable"}, None, "LOW"),
        ({"reasoning_effort": "low"}, None, "LOW"),
        ({"reasoning_effort": "medium"}, None, "MEDIUM"),
        ({"reasoning_effort": "high"}, "LOW", "HIGH"),
        ({"thinking": {"type": "disabled"}}, None, "LOW"),
        ({"thinking": {"type": "enabled", "budget_tokens": 200}}, None, "LOW"),
        ({"thinking": {"type": "enabled", "budget_tokens": 1024}}, None, "LOW"),
        ({"thinking": {"type": "enabled", "budget_tokens": 1025}}, None, "MEDIUM"),
        ({"thinking": {"type": "enabled"}}, "HIGH", "HIGH"),
        ({"thinkingConfig": {"thinkingBudget": 50}}, None, "LOW"),
        ({"thinkingConfig": {"thinkingLevel": "minimal"}}, None, "LOW"),
        ({"thinking_config": {"thinking_budget": 8192}}, None, "MEDIUM"),
    ],
)
def test_thinking_options_map_to_one_level(kwargs, thinking_level, level):
    request = apply_gemini4_policy(_request(**kwargs), thinking_level=thinking_level)
    assert request["thinkingConfig"] == {"thinkingLevel": level}
    for key in ("reasoning_effort", "thinking", "thinking_config"):
        assert key not in request


@pytest.mark.unit
def test_bare_platform_id_is_routed_to_its_configured_provider():
    def routed(**kwargs):
        return apply_gemini4_policy(_request(**kwargs))["model"]

    assert routed(model="gemini-4-hydrogen") == HYDROGEN
    # An explicit provider, a qualified id, or an id the platform does not
    # configure is kept.
    explicit = routed(model="gemini-4-hydrogen", custom_llm_provider="gemini")
    assert explicit == "gemini-4-hydrogen"
    # So is a caller's own key: it never goes to Vertex AI's platform identity.
    assert routed(model="gemini-4-hydrogen", api_key="customer-key") == (
        "gemini-4-hydrogen"
    )
    assert routed(model="gemini/gemini-4-hydrogen") == "gemini/gemini-4-hydrogen"
    assert routed(model="gemini-4-argon") == "gemini-4-argon"
    # Only Gemini 4: other bare platform ids are left exactly as they are.
    for bare in ("gemini-3.7-flash", "gemini-3.8-flash", "gemini-3.5-flash-lite"):
        request = {"model": bare, "messages": MESSAGES}
        assert apply_gemini4_policy(request) is request
        assert request["model"] == bare


@pytest.mark.unit
def test_level_casing_comes_from_one_constant(monkeypatch):
    monkeypatch.setattr(policy, "THINKING_LEVEL_UPPERCASE", False)
    assert apply_gemini4_policy(_request())["thinkingConfig"] == {
        "thinkingLevel": "medium"
    }


@pytest.mark.unit
def test_model_config_default_level_is_medium():
    hydrogen = ModelConfigs.get_config(HYDROGEN)
    assert hydrogen is not None and hydrogen.thinking_level == "MEDIUM"
    assert ModelConfigs.get_config(FLASH_3_7).thinking_level is None


@pytest.mark.unit
def test_rejected_fields_are_removed_and_caps_clamped():
    request = apply_gemini4_policy(
        _request(
            frequency_penalty=0.2,
            presence_penalty=0.2,
            top_k=40,
            n=1,
            max_tokens=100_000,
            max_output_tokens=70_000,
            max_completion_tokens=1_000,
            cached_content="cachedContents/1",
            cachedContent="cachedContents/1",
            temperature=0.2,
            top_p=0.9,
        )
    )
    for key in (
        "frequency_penalty",
        "presence_penalty",
        "top_k",
        "n",
        "cached_content",
        "cachedContent",
    ):
        assert key not in request
    assert request["max_tokens"] == request["max_output_tokens"] == 65_536
    assert request["max_completion_tokens"] == 1_000
    assert request["temperature"] == 0.2 and request["top_p"] == 0.9


@pytest.mark.unit
def test_more_than_one_candidate_is_refused():
    with pytest.raises(Gemini4RequestError, match="n must be 1"):
        apply_gemini4_policy(_request(n=2))


@pytest.mark.unit
def test_cache_control_is_removed_without_touching_the_caller_messages():
    messages = [
        {
            "role": "system",
            "cache_control": {"type": "ephemeral"},
            "content": [
                {"type": "text", "text": "persona", "cache_control": {"type": "x"}},
                "plain",
            ],
        },
        {"role": "user", "content": "hi"},
    ]
    before = copy.deepcopy(messages)
    request = apply_gemini4_policy(_request(messages=messages))
    assert request["messages"] == [
        {"role": "system", "content": [{"type": "text", "text": "persona"}, "plain"]},
        {"role": "user", "content": "hi"},
    ]
    assert messages == before


@pytest.mark.unit
@pytest.mark.parametrize(
    "messages,ok",
    [
        ([{"role": "user", "content": "q"}], True),
        ([{"role": "user", "content": "q"}, {"role": "system", "content": "s"}], True),
        (
            [
                {"role": "user", "content": "q"},
                {"role": "assistant", "content": None, "tool_calls": []},
                {"role": "tool", "content": "r", "tool_call_id": "1"},
            ],
            True,
        ),
        ([], True),
        (
            [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}],
            False,
        ),
        (
            [
                {"role": "assistant", "content": "a"},
                {"role": "system", "content": "late system"},
            ],
            False,
        ),
        ([{"role": "user", "parts": "q"}, {"role": "model", "parts": "a"}], False),
    ],
)
def test_a_history_must_end_on_an_open_turn(messages, ok):
    if ok:
        apply_gemini4_policy(_request(messages=messages))
    else:
        with pytest.raises(Gemini4RequestError, match="ends on a model turn"):
            apply_gemini4_policy(_request(messages=messages))


@pytest.mark.unit
@pytest.mark.parametrize("bad", [{"reasoning_effort": "max"}, {"n": 3}])
def test_invalid_options_raise_a_value_error(bad):
    # A ValueError subclass: callers' generic handling still sees a ValueError.
    with pytest.raises(ValueError):
        apply_gemini4_policy(_request(**bad))
    with pytest.raises(ValueError):
        apply_gemini4_policy(_request(), thinking_level="EXTREME")


@pytest.mark.unit
def test_policy_is_idempotent():
    once = apply_gemini4_policy(
        _request(reasoning_effort="low", frequency_penalty=0.1), thinking_level="HIGH"
    )
    assert apply_gemini4_policy(once, thinking_level="HIGH") == once
    assert apply_gemini4_policy(dict(once)) == once


@pytest.mark.unit
def test_non_string_site_levels_are_ignored():
    # e.g. a Mock standing in for an LLM instance.
    assert _level(apply_gemini4_policy(_request(), thinking_level=object())) == "MEDIUM"


@pytest.mark.unit
def test_gateway_level():
    assert gateway_reasoning_effort({"model": HYDROGEN}) == "medium"
    assert gateway_reasoning_effort({"model": HYDROGEN}, thinking_level="LOW") == "low"
    prepared = apply_gemini4_policy(_request(reasoning_effort="high"))
    assert gateway_reasoning_effort(prepared, thinking_level="LOW") == "high"
    assert gateway_reasoning_effort({"model": FLASH_3_7}, thinking_level="LOW") is None
    assert gateway_reasoning_effort({"model": "gpt-4o"}) is None


@pytest.mark.unit
@pytest.mark.parametrize(
    "model,cap,expected",
    [
        (HYDROGEN, 100, 2048),
        ("gemini-4-hydrogen", 400, 2048),
        (HYDROGEN, 4000, 4000),
        (FLASH_3_7, 100, 100),
        (FLASH_3_7, 400, 400),
    ],
)
def test_classification_caps_grow_only_for_gemini_4(model, cap, expected):
    assert classification_max_tokens(model, cap) == expected


@pytest.mark.unit
def test_every_allowed_platform_model_uses_a_supported_location():
    allowed = {
        model for tier in model_config._POLICY.values() for model in tier["allowed"]
    }
    assert HYDROGEN in model_config._POLICY["standard"]["allowed"]
    for model in allowed:
        # Multi-region endpoints serve every allowed model; Gemini 4 is served
        # only from them, never from a single region such as us-central1. The
        # main path reads the location from the general lookups.
        assert ModelConfigs.get_vertex_location(model) in {"global", "us", "eu"}
        bare = model.removeprefix("vertex_ai/")
        assert ModelConfigs.get_vertex_location(bare) in {"global", "us", "eu"}


# --- LiteLLM registration -------------------------------------------------


@pytest.mark.unit
def test_registration_gives_litellm_the_model_capabilities_and_price():
    policy.register_litellm_models()
    info = litellm.get_model_info("gemini-4-hydrogen", custom_llm_provider="vertex_ai")
    assert info["max_input_tokens"] == 1_048_576
    assert info["max_output_tokens"] == 65_536
    assert info["input_cost_per_token"] == 1.5e-06
    assert info["output_cost_per_token"] == 7.5e-06
    assert info["cache_read_input_token_cost"] == 7.5e-08
    assert litellm.supports_system_messages(HYDROGEN, None)
    assert litellm.supports_response_schema(HYDROGEN, None)
    assert litellm.supports_function_calling(HYDROGEN)
    assert litellm.supports_reasoning(HYDROGEN)


@pytest.mark.unit
def test_registration_survives_a_price_map_reload(monkeypatch):
    from litellm.utils import reapply_runtime_model_cost_registrations

    policy.register_litellm_models()
    # A reload adopts a fresh map object, which does not list Gemini 4 yet.
    fresh = {
        k: v for k, v in litellm.model_cost.items() if "gemini-4-hydrogen" not in k
    }
    monkeypatch.setattr(litellm, "model_cost", fresh)
    reapply_runtime_model_cost_registrations()
    assert litellm.supports_system_messages(HYDROGEN, None)

    # Our own check also re-registers on a map it has not written to.
    replaced = {k: v for k, v in fresh.items() if "gemini-4-hydrogen" not in k}
    monkeypatch.setattr(litellm, "model_cost", replaced)
    apply_gemini4_policy(_request())
    assert litellm.supports_system_messages(HYDROGEN, None)


@pytest.mark.unit
def test_litellm_records_a_cost_for_the_call():
    policy.register_litellm_models()
    with capture_vertex() as wire:
        response = litellm.completion(
            **apply_gemini4_policy(
                {"model": HYDROGEN, "messages": MESSAGES, "vertex_location": "global"}
            )
        )
    assert wire.last
    cost = response._hidden_params.get("response_cost")
    assert cost == pytest.approx(3 * 1.5e-06 + 1 * 7.5e-06)


@pytest.mark.unit
@pytest.mark.parametrize(
    "entrypoint,call,registers_on_import",
    [
        # Importing the LLM class registers Gemini 4; its next call re-checks.
        (
            "from agentic_eval.core.llm import llm as llm_module\n"
            "from agentic_eval.core.llm.llm import LLM\n"
            "llm_module.log_to_clickhouse = lambda data: None\n"
            "LLM._init_client = lambda self, api_key: None",
            "LLM(provider='vertex_ai', model_name=MODEL, temperature=0.2, "
            "max_tokens=1000)._get_completion_content(MESSAGES)\n"
            "response = None",
            True,
        ),
        # A process that only uses the policy registers before each call.
        (
            "from agentic_eval.core.llm.gemini4_policy import apply_gemini4_policy",
            "response = litellm.completion(**apply_gemini4_policy("
            "{'model': MODEL, 'messages': MESSAGES, 'vertex_location': 'global'}))",
            False,
        ),
    ],
)
def test_registration_is_reapplied_after_the_price_map_is_replaced(
    entrypoint, call, registers_on_import
):
    # A fresh process loads LiteLLM's bundled or remote map on import. The
    # remote map may already list Hydrogen, so the probe then replaces the map
    # with one that does not, as a price-data reload would, and checks that
    # the next Gemini 4 call puts the entry back before it is sent.
    probe = "\n".join(
        [
            "import django; django.setup()",
            "import json, litellm",
            "from litellm.utils import _invalidate_model_cost_lowercase_map",
            "from ee.tests.agentic_eval.tests.vertex_wire import capture_vertex",
            entrypoint,
            "MODEL = 'vertex_ai/gemini-4-hydrogen'",
            "MESSAGES = [{'role': 'system', 'content': 'Grade it.'}, "
            "{'role': 'user', 'content': 'hi'}]",
            "loaded = MODEL in litellm.model_cost",
            "litellm.model_cost = {k: v for k, v in litellm.model_cost.items() "
            "if 'gemini-4-hydrogen' not in k}",
            "_invalidate_model_cost_lowercase_map()",
            "try:",
            "    litellm.get_model_info(MODEL)",
            "    removed = False",
            "except Exception:",
            "    removed = True",
            "with capture_vertex() as wire:",
            *(f"    {line}" for line in call.splitlines()),
            "body = wire.last['body']",
            "system = body.get('systemInstruction') or body.get('system_instruction')",
            "info = litellm.get_model_info(MODEL)",
            "print(json.dumps({'loaded': loaded, 'removed': removed, "
            "'system': system, 'input': info['input_cost_per_token'], "
            "'cost': response and response._hidden_params.get('response_cost')}))",
        ]
    )
    env = {**os.environ, "DJANGO_SETTINGS_MODULE": "tfc.settings.test"}
    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=Path(__file__).resolve().parents[4],
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stderr[-4000:]
    report = json.loads(result.stdout.strip().splitlines()[-1])
    if registers_on_import:
        # Registered on import, whichever map loaded.
        assert report["loaded"] is True
    # The replacement really removed it, so what follows is not the remote map.
    assert report["removed"] is True
    # Re-registered before the call: the system prompt is not folded into the
    # user turn, and the registered price applies.
    assert "Grade it." in json.dumps(report["system"])
    assert report["input"] == 1.5e-06
    if not registers_on_import:
        assert report["cost"] == pytest.approx(3 * 1.5e-06 + 1 * 7.5e-06)


# --- Price rows: gateway and collector ------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[5]
PRICE_TABLES = (
    "agentcc-gateway/internal/modeldb/litellm.json",
    "fi-collector/pkg/pricing/model_prices.json",
)
PRICE_FIELDS = (
    "input_cost_per_token",
    "output_cost_per_token",
    "output_cost_per_reasoning_token",
    "cache_read_input_token_cost",
)


@pytest.mark.unit
def test_gateway_and_collector_price_hydrogen_alike():
    expected = {
        field: policy.LITELLM_MODEL_INFO[HYDROGEN][field] for field in PRICE_FIELDS
    }
    for table in PRICE_TABLES:
        rows = json.loads((REPO_ROOT / table).read_text())
        for key in (HYDROGEN, "gemini/gemini-4-hydrogen", "gemini-4-hydrogen"):
            assert key in rows, (table, key)
            prices = {field: rows[key].get(field) for field in PRICE_FIELDS}
            assert prices == expected, (table, key, prices)


# --- Non-retryable errors through the LLM class ---------------------------


@pytest.fixture
def offline_llm(monkeypatch):
    monkeypatch.setattr(llm_module, "log_to_clickhouse", lambda data: None)
    monkeypatch.setattr(llm_module, "RETRY_DELAY", 0)
    monkeypatch.setattr(LLM, "_init_client", lambda self, api_key: None)

    def make(model=HYDROGEN, **kwargs):
        return LLM(
            provider="vertex_ai",
            model_name=model,
            temperature=0.2,
            max_tokens=50000,
            **kwargs,
        )

    return make


@pytest.mark.unit
def test_a_prefilled_history_fails_once_without_retry_or_fallback(offline_llm):
    messages = MESSAGES + [{"role": "assistant", "content": "Yes, because"}]
    with capture_vertex() as wire:
        with pytest.raises(Gemini4RequestError):
            offline_llm()._get_completion_content(messages)
        with pytest.raises(Gemini4RequestError):
            asyncio.run(offline_llm()._get_completion_content_async(messages))
    assert wire.requests == []


@pytest.mark.unit
def test_site_level_reaches_the_wire(offline_llm):
    with capture_vertex() as wire:
        offline_llm(thinking_level="LOW")._get_completion_content(MESSAGES)
    config = wire.last["body"]["generationConfig"]
    assert config["thinkingConfig"]["thinkingLevel"].upper() == "LOW"


# --- Controls: the policy leaves today's default untouched ------------------


def _flash_bodies(offline_llm, monkeypatch):
    """Bodies sent for 3.7 Flash through every path the policy is wired into."""
    from ee.agent_opt.generators import litellm_generator

    monkeypatch.setattr(
        "ee.usage.services.gateway_llm_client.get_gateway_client", lambda: None
    )
    response_format = {
        "type": "json_schema",
        "json_schema": {"name": "v", "schema": {"type": "object"}},
    }
    tools = [
        {
            "type": "function",
            "function": {"name": "f", "parameters": {"type": "object"}},
        }
    ]
    payload = {
        "model": FLASH_3_7,
        "messages": MESSAGES,
        "max_tokens": 8100,
        "reasoning_effort": "low",
    }
    with capture_vertex('{"v": 1}') as wire:
        llm = offline_llm(FLASH_3_7)
        llm._get_completion_content(MESSAGES, thinking_budget=200)
        llm._get_completion_content(MESSAGES, response_format=response_format)
        llm._get_completion_with_tools(MESSAGES, tools)
        llm._handle_final_fallback(MESSAGES, payload)
        asyncio.run(llm._handle_final_fallback_async(MESSAGES, payload))
        llm.call_llm(MESSAGES, provider="vertex_ai")
        offline_llm(FLASH_3_7, thinking_level="LOW")._get_completion_content(MESSAGES)
        litellm_generator.LiteLLMGenerator(FLASH_3_7, "{q}").generate(
            {"q": "hi"}, frequency_penalty=0.1
        )
    return [(r["url"], r["body"]) for r in wire.requests]


@pytest.mark.unit
def test_flash_requests_are_byte_for_byte_unchanged_by_the_policy(
    offline_llm, monkeypatch
):
    with_policy = _flash_bodies(offline_llm, monkeypatch)
    from ee.agent_opt.generators import litellm_generator

    def identity(kwargs, **_):
        return kwargs

    monkeypatch.setattr(policy, "apply_gemini4_policy", identity)
    monkeypatch.setattr(litellm_generator, "apply_gemini4_policy", identity)
    without_policy = _flash_bodies(offline_llm, monkeypatch)
    assert len(with_policy) == 8
    assert json.dumps(with_policy, sort_keys=True) == json.dumps(
        without_policy, sort_keys=True
    )
