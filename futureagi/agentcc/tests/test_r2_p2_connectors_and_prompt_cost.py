"""Regression tests for Round-2 P2/P3 Connectors & Gateway Prompt Costing findings.

Covers:
- Finding #3: Missing REST runtime URL sets ``unavailable_reason='rest_runtime_not_configured'``
  instead of presenting REST connectors (Okta, Jira) as local-machine-only apps.
- Finding #4: ``openrouter/openai/gpt-4o-mini`` prompt runs price via the exact
  provider-qualified catalog row ($0.15/$0.60) rather than stripping to bare
  ``response.model`` when provider-qualified and bare prices differ.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from agentcc.services import connector_catalog as catalog
from agentic_eval.core_evals.fi_utils.token_count_helper import calculate_total_cost
from agentic_eval.core_evals.run_prompt.litellm_response import RunPrompt
from agentic_eval.core_evals.run_prompt.model_pricing import get_model_pricing


def test_missing_rest_runtime_marks_rest_apps_with_rest_runtime_not_configured(
    monkeypatch, settings
):
    settings.AGENTCC_CONNECTORS_RUNTIME_URL = ""
    monkeypatch.delenv("AGENTCC_CONNECTORS_RUNTIME_URL", raising=False)
    bundle = catalog.load_bundle()
    for slug in ("okta", "jira"):
        entry = bundle.apps[slug]
        card = catalog._app_record(entry, [], org=None)
        assert card is not None
        assert card["status"] == "coming_soon"
        assert (
            card.get("unavailable_reason") == catalog.REST_RUNTIME_NOT_CONFIGURED
        ), f"{slug} should report rest_runtime_not_configured when runtime URL is unset"


def test_openrouter_gpt_4o_mini_and_bare_gpt_4o_mini_priced_at_015_060():
    for model_name in ("openrouter/openai/gpt-4o-mini", "gpt-4o-mini"):
        pricing = get_model_pricing(model_name)
        assert pricing is not None
        assert pricing["input_per_1M_tokens"] == pytest.approx(0.15)
        assert pricing["output_per_1M_tokens"] == pytest.approx(0.60)

    # Exact token counts from QA repro (27 input + 11 output tokens) -> ~$0.000011, NOT $0.000098
    cost = calculate_total_cost(
        "openrouter/openai/gpt-4o-mini",
        {"prompt_tokens": 27, "completion_tokens": 11},
    )
    assert cost["prompt_cost"] == pytest.approx(0.000004, abs=1e-6)
    assert cost["completion_cost"] == pytest.approx(0.000007, abs=1e-6)
    assert cost["total_cost"] == pytest.approx(0.000011, abs=1e-6)


def test_run_prompt_cost_model_prefers_provider_qualified_model_over_stripped_response_model():
    rp = object.__new__(RunPrompt)
    rp.model = "openrouter/openai/gpt-4o-mini"

    # OpenRouter responses frequently return stripped/dated model IDs like
    # "openai/gpt-4o-mini" or "gpt-4o-mini-2024-07-18".
    assert rp._cost_model_name("gpt-4o-mini-2024-07-18") == "openrouter/openai/gpt-4o-mini"
    assert rp._cost_model_name("openai/gpt-4o-mini") == "openrouter/openai/gpt-4o-mini"

    # Verify with synthetic diverging catalog rows that exact provider-qualified
    # pricing wins over a higher bare-name row.
    fake_models = [
        {
            "model_name": "synthetic-mini",
            "providers": "openai",
            "pricing": {"input_per_1M_tokens": 2.0, "output_per_1M_tokens": 4.0},
        },
        {
            "model_name": "openrouter/openai/synthetic-mini",
            "providers": "openrouter",
            "pricing": {"input_per_1M_tokens": 0.15, "output_per_1M_tokens": 0.60},
        },
    ]
    from agentic_eval.core_evals.run_prompt import model_pricing

    model_pricing.get_model_info.cache_clear()
    model_pricing.get_model_pricing.cache_clear()
    try:
        with patch.object(model_pricing, "AVAILABLE_MODELS", fake_models):
            rp_synth = object.__new__(RunPrompt)
            rp_synth.model = "openrouter/openai/synthetic-mini"
            chosen = rp_synth._cost_model_name("synthetic-mini")
            assert chosen == "openrouter/openai/synthetic-mini"
            cost = calculate_total_cost(
                chosen, {"prompt_tokens": 1_000_000, "completion_tokens": 1_000_000}
            )
            assert cost["prompt_cost"] == pytest.approx(0.15)
            assert cost["completion_cost"] == pytest.approx(0.60)
            assert cost["total_cost"] == pytest.approx(0.75)
    finally:
        model_pricing.get_model_info.cache_clear()
        model_pricing.get_model_pricing.cache_clear()
