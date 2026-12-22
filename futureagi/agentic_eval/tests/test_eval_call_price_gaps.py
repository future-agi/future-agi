"""What an eval call is charged for cached input and for the Gemini 2.5 names.

The usage objects are built by LiteLLM's own provider code, so each test sees
the fields a real response carries.
"""

from decimal import Decimal
from types import SimpleNamespace

import litellm
import pytest
from litellm.llms.anthropic.chat.transformation import AnthropicConfig
from litellm.llms.vertex_ai.gemini.vertex_and_google_ai_studio_gemini import (
    VertexGeminiConfig,
)

from agentic_eval.core.llm import llm as llm_module

PROMPT, CACHED, COMPLETION = 100_000, 80_000, 10_000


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
            cost=llm.cost, token_usage=llm.token_usage, evaluator=None, model_used=model
        ),
        custom_eval_config=None,
        ws_id=None,
        api_call_log_row=None,
        model=model,
    )

    assert [event.amount for event in events] == [pytest.approx(credits)]
