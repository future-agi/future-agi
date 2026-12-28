"""What an eval call is charged for cached input and for the Gemini 2.5 names.

The usage objects are built by LiteLLM's own provider code, so each test sees
the fields a real response carries.
"""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import litellm
import pytest
from litellm.llms.anthropic.chat.transformation import AnthropicConfig
from litellm.llms.azure_ai.anthropic.transformation import AzureAnthropicConfig
from litellm.llms.bedrock.chat.converse_transformation import AmazonConverseConfig
from litellm.llms.vertex_ai.gemini.vertex_and_google_ai_studio_gemini import (
    VertexGeminiConfig,
)
from openai.types import CompletionUsage

from agentic_eval.core.llm import llm as llm_module
from agentic_eval.core_evals.fi_utils.token_count_helper import calculate_total_cost
from agentic_eval.core_evals.run_prompt import model_pricing

PROMPT, CACHED, COMPLETION = 100_000, 80_000, 10_000
# When the Gemini token prices start, and a day after it.
STARTS = datetime(2027, 2, 1, tzinfo=UTC)
PRICED_AT = STARTS + timedelta(days=1)


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    monkeypatch.setattr(model_pricing, "_utcnow", lambda: PRICED_AT)


def _anthropic_usage():
    return AnthropicConfig().calculate_usage(
        usage_object={
            "input_tokens": PROMPT - CACHED,
            "cache_read_input_tokens": CACHED,
            "output_tokens": COMPLETION,
        },
        reasoning_content=None,
    )


def _openai_usage():
    return litellm.Usage(
        prompt_tokens=PROMPT,
        completion_tokens=COMPLETION,
        total_tokens=PROMPT + COMPLETION,
        prompt_tokens_details={"cached_tokens": CACHED},
    )


def _gemini_usage():
    return VertexGeminiConfig._calculate_usage(
        completion_response={
            "usageMetadata": {
                "promptTokenCount": PROMPT,
                "candidatesTokenCount": COMPLETION,
                "totalTokenCount": PROMPT + COMPLETION,
                "cachedContentTokenCount": CACHED,
            }
        }
    )


def _uncached_usage():
    return litellm.Usage(
        prompt_tokens=PROMPT,
        completion_tokens=COMPLETION,
        total_tokens=PROMPT + COMPLETION,
    )


def _priced_call(model, usage):
    llm = llm_module.LLM.__new__(llm_module.LLM)
    llm.model_name = model
    llm.is_judge = False
    llm.cost = {"total_cost": 0, "prompt_cost": 0, "completion_cost": 0}
    llm.token_usage = {"total_tokens": 0, "prompt_tokens": 0, "completion_tokens": 0}
    llm._record_call(SimpleNamespace(usage=usage, _hidden_params={}))
    return llm


@pytest.mark.parametrize(
    ("model", "usage", "cost"),
    [
        # 20k uncached and 80k cached input, 10k output, at the model's rates.
        ("claude-sonnet-4-20250514", _anthropic_usage, 0.234),
        ("gpt-5.1", _openai_usage, 0.135),
        ("vertex_ai/gemini-2.5-pro", _gemini_usage, 0.135),
    ],
    ids=["anthropic", "openai", "gemini"],
)
def test_cached_input_is_charged_at_the_cached_rate(model, usage, cost):
    llm = _priced_call(model, usage())

    assert llm.cost["total_cost"] == pytest.approx(cost)


@pytest.mark.parametrize(
    ("model", "cost"),
    [
        ("gemini/gemini-2.5-pro", 0.225),
        ("gemini-2.5-pro", 0.225),
        ("gemini/gemini-2.5-flash", 0.055),
        ("gemini-2.5-flash", 0.055),
    ],
)
def test_gemini_2_5_tokens_have_a_price(model, cost):
    llm = _priced_call(model, _uncached_usage())

    assert llm.cost["total_cost"] == pytest.approx(cost)


def _cost(usage, model="gpt-5.1"):
    return calculate_total_cost(model, usage)["total_cost"]


def _counts(**extra):
    return {"prompt_tokens": PROMPT, "completion_tokens": COMPLETION, **extra}


@pytest.mark.parametrize(
    "usage",
    [
        _counts(cached_input_tokens=CACHED),
        _counts(cache_read_input_tokens=CACHED),
        _counts(prompt_tokens_details={"cached_tokens": CACHED}),
        _counts(prompt_tokens_details=SimpleNamespace(cached_tokens=CACHED)),
        dict(_openai_usage()),
        dict(
            CompletionUsage(
                prompt_tokens=PROMPT,
                completion_tokens=COMPLETION,
                total_tokens=PROMPT + COMPLETION,
                prompt_tokens_details={"cached_tokens": CACHED},
            )
        ),
    ],
    ids=["own-name", "cache-read", "details-dict", "details-object", "litellm", "sdk"],
)
def test_cached_count_is_read_under_each_name(usage):
    assert _cost(usage) == pytest.approx(0.135)


def test_explicit_zero_cached_input_tokens_wins():
    usage = _counts(
        cached_input_tokens=0, prompt_tokens_details={"cached_tokens": CACHED}
    )

    assert _cost(usage) == pytest.approx(0.225)


def test_zero_cache_read_falls_back_to_details():
    usage = _counts(
        cache_read_input_tokens=0, prompt_tokens_details={"cached_tokens": CACHED}
    )

    assert _cost(usage) == pytest.approx(0.135)


@pytest.mark.parametrize(
    "usage",
    [
        {"prompt_tokens": -100, "completion_tokens": 0, "cached_input_tokens": 50},
        {"prompt_tokens": True, "completion_tokens": 0},
        {"prompt_tokens": "x", "completion_tokens": 0},
        {"prompt_tokens": 0, "completion_tokens": -5},
        {"prompt_tokens": float("nan"), "completion_tokens": float("inf")},
    ],
    ids=["negative-prompt", "bool", "text", "negative-completion", "not-finite"],
)
def test_bad_counts_never_price_negative(usage):
    assert _cost(usage) == 0


@pytest.mark.parametrize(
    "prompt", [str(PROMPT), float(PROMPT), Decimal(PROMPT)], ids=["str", "float", "dec"]
)
def test_other_number_types_are_priced(prompt):
    usage = {"prompt_tokens": prompt, "completion_tokens": COMPLETION}

    assert _cost(usage) == pytest.approx(0.225)


def test_a_model_without_a_cached_rate_ignores_the_count():
    plain = _cost(_counts(), "gpt-4o")

    assert _cost(_counts(cached_input_tokens=CACHED), "gpt-4o") == plain


def test_cached_above_prompt_is_clamped_per_call():
    llm = _priced_call(
        "gpt-5.1",
        SimpleNamespace(
            prompt_tokens=10,
            completion_tokens=0,
            total_tokens=10,
            cache_read_input_tokens=50,
        ),
    )
    llm._record_call(
        SimpleNamespace(
            usage=SimpleNamespace(
                prompt_tokens=100, completion_tokens=0, total_tokens=100
            ),
            _hidden_params={},
        )
    )

    assert llm.token_usage["cache_read_input_tokens"] == 10
    # 10 cached and 100 ordinary input tokens.
    assert llm.cost["total_cost"] == pytest.approx(0.000126)


def _bedrock_converse_usage():
    return AmazonConverseConfig().transform_usage(
        {
            "inputTokens": PROMPT - CACHED,
            "cacheReadInputTokens": CACHED,
            "outputTokens": COMPLETION,
            "totalTokens": PROMPT + COMPLETION,
        }
    )


def _azure_anthropic_usage():
    return AzureAnthropicConfig().calculate_usage(
        usage_object={
            "input_tokens": PROMPT - CACHED,
            "cache_read_input_tokens": CACHED,
            "output_tokens": COMPLETION,
        },
        reasoning_content=None,
    )


@pytest.mark.parametrize(
    "usage", [_bedrock_converse_usage, _azure_anthropic_usage], ids=["bedrock", "azure"]
)
def test_bedrock_and_azure_cached_usage(usage):
    llm = _priced_call("claude-sonnet-4-20250514", usage())

    assert llm.cost["total_cost"] == pytest.approx(0.234)


@pytest.mark.parametrize(
    ("model", "uncached", "cached"),
    [
        ("gemini/gemini-2.5-pro", 0.225, 0.117),
        ("gemini/gemini-2.5-flash", 0.055, 0.0334),
        ("gemini/gemini-2.5-flash-lite", 0.014, 0.0068),
        ("gemini/gemini-2.0-flash", 0.014, 0.008),
        ("gemini/gemini-2.0-flash-lite", 0.0105, 0.006),
    ],
)
def test_the_five_gemini_rows_are_priced_by_tokens(model, uncached, cached):
    assert _cost(_counts(), model) == pytest.approx(uncached)
    assert _cost(_counts(cached_input_tokens=CACHED), model) == pytest.approx(cached)


def test_gemini_2_5_pro_has_the_gemini_api_rates_and_vertex_keeps_its_own():
    for name in (
        "gemini/gemini-2.5-pro",
        "gemini-2.5-pro",
        "google/gemini-2.5-pro",
        "openrouter/google/gemini-2.5-pro",
        "vertex/gemini-2.5-pro",
    ):
        assert model_pricing.get_model_pricing(name) == {
            "input_per_1M_tokens": 1.5,
            "cached_input_per_1M_tokens": 0.15,
            "output_per_1M_tokens": 7.5,
        }, name
    assert model_pricing.get_model_pricing("vertex_ai/gemini-2.5-pro") == {
        "input_per_1M_tokens": 1.25,
        "cached_input_per_1M_tokens": 0.125,
        "output_per_1M_tokens": 10.0,
    }


@pytest.mark.parametrize(
    "price_file",
    [
        "agentcc-gateway/internal/modeldb/litellm.json",
        "fi-collector/pkg/pricing/model_prices.json",
    ],
    ids=["gateway", "collector"],
)
def test_gemini_2_5_pro_token_rates_in_the_price_files(price_file):
    path = Path(__file__).resolve().parents[3] / price_file
    row = json.loads(path.read_text())["gemini/gemini-2.5-pro"]

    token_rates = {k: v for k, v in row.items() if "_per_token" in k or "_read_" in k}

    # Every tier, and no dearer rate for a long prompt.
    assert token_rates == pytest.approx(
        {
            "input_cost_per_token": 1.5e-06,
            "output_cost_per_token": 7.5e-06,
            "cache_read_input_token_cost": 1.5e-07,
            "input_cost_per_token_batches": 7.5e-07,
            "output_cost_per_token_batches": 3.75e-06,
            "cache_read_input_token_cost_batches": 7.5e-08,
            "input_cost_per_token_flex": 7.5e-07,
            "output_cost_per_token_flex": 3.75e-06,
            "cache_read_input_token_cost_flex": 7.5e-08,
            "input_cost_per_token_priority": 2.7e-06,
            "output_cost_per_token_priority": 1.35e-05,
            "cache_read_input_token_cost_priority": 2.7e-07,
        },
        rel=1e-9,
        abs=0,
    )


@pytest.mark.parametrize(
    ("model", "cost"),
    [
        ("gemini-2.5-flash-lite", 0.014),
        ("gemini-2.0-flash", 0.014),
        ("google/gemini-2.5-pro", 0.225),
        ("vertex/gemini-2.5-flash", 0.055),
        ("openrouter/google/gemini-2.5-pro", 0.225),
        ("vertex_ai/gemini-2.0-flash", 0.014),
        ("vertex_ai/gemini-2.0-flash-lite", 0.0105),
    ],
)
def test_other_spellings_are_token_priced(model, cost):
    assert _cost(_counts(), model) == pytest.approx(cost)


GEMINI_SPELLINGS = (
    "gemini/gemini-2.5-pro",
    "gemini-2.5-pro",
    "google/gemini-2.5-pro",
    "vertex/gemini-2.5-flash",
    "openrouter/google/gemini-2.5-pro",
    "vertex_ai/gemini-2.0-flash",
    "vertex_ai/gemini-2.0-flash-lite",
    "gemini/gemini-2.5-flash-lite",
)


@pytest.mark.parametrize("model", GEMINI_SPELLINGS)
def test_before_the_start_these_names_keep_their_old_prices(monkeypatch, model):
    monkeypatch.setattr(
        model_pricing, "_utcnow", lambda: STARTS - timedelta(microseconds=1)
    )

    pricing = model_pricing.get_model_pricing(model)

    assert sorted(pricing) == ["input_per_1k_characters", "output_per_1k_characters"]
    assert _cost(_counts(), model) == 0


@pytest.mark.parametrize("model", GEMINI_SPELLINGS)
def test_usage_from_before_the_start_stays_at_the_old_price_afterwards(model):
    before = STARTS - timedelta(microseconds=1)

    assert calculate_total_cost(model, _counts(), at=before)["total_cost"] == 0
    assert calculate_total_cost(model, _counts(), at=STARTS)["total_cost"] > 0


@pytest.mark.parametrize("model", GEMINI_SPELLINGS)
def test_the_start_is_listed_as_a_price_change(model):
    assert model_pricing.price_changes(model) == (STARTS,)


def test_other_models_gain_no_price_change():
    assert model_pricing.price_changes("gpt-5.1") == ()


@pytest.mark.requires_ee
@pytest.mark.parametrize(
    ("model", "usage", "credits"),
    [
        # (model cost + the 0.0005 per-run fee) / 0.01 dollars a credit.
        ("claude-sonnet-4-20250514", _anthropic_usage, 23.45),
        ("gpt-5.1", _openai_usage, 13.55),
        ("gemini/gemini-2.5-pro", _uncached_usage, 22.55),
        ("gemini/gemini-2.5-flash", _uncached_usage, 5.55),
    ],
    ids=["anthropic-cached", "openai-cached", "gemini-pro", "gemini-flash"],
)
def test_the_credits_emitted_for_a_tracer_eval(monkeypatch, model, usage, credits):
    """An agent evaluator's run is charged its model cost."""
    from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator
    from ee.usage.services import emitter
    from ee.usage.services.config import BillingConfig
    from tracer.utils.eval import _emit_eval_billing

    config = BillingConfig.__new__(BillingConfig)
    config._schema = SimpleNamespace(
        ai_cost_markup=Decimal("1.0"), eval_per_run_fee=Decimal("0.0005")
    )
    monkeypatch.setattr(BillingConfig, "get", classmethod(lambda cls: config))
    events = []
    monkeypatch.setattr(emitter, "emit", events.append)
    llm = _priced_call(model, usage())

    _emit_eval_billing(
        org_id="org",
        api_call_type="custom_prompt_evaluator",
        source_id="source",
        target_type="span",
        result=SimpleNamespace(
            cost=llm.cost,
            token_usage=llm.token_usage,
            evaluator=AgentEvaluator.__new__(AgentEvaluator),
            model_used=model,
        ),
        custom_eval_config=None,
        ws_id=None,
        api_call_log_row=None,
        model=model,
    )

    assert [event.amount for event in events] == [pytest.approx(credits)]
