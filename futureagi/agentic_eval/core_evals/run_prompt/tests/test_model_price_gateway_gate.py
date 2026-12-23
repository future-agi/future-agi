"""Regression tests for the FA model price table (OME-1597).

- The all-row gateway gate in test_model_pricing.py must fail on a real drift.
- Named models carry the provider list price.
- A newer model version never inherits an older version's price.
"""

import copy
from datetime import UTC, datetime

import pytest

from agentic_eval.core_evals.fi_utils.token_count_helper import calculate_total_cost
from agentic_eval.core_evals.run_prompt import available_models
from agentic_eval.core_evals.run_prompt.model_pricing import get_model_pricing
from agentic_eval.core_evals.run_prompt.tests.test_model_pricing import (
    test_all_shared_available_models_match_litellm_gateway_within_1pct as gateway_gate,
)


def _catalog_with_input_price_scaled(model_name, factor):
    catalog = copy.deepcopy(available_models.AVAILABLE_MODELS)
    rows = [row for row in catalog if row.get("model_name") == model_name]
    assert len(rows) == 1, f"{model_name} must appear once in AVAILABLE_MODELS"
    rows[0]["pricing"]["input_per_1M_tokens"] *= factor
    return catalog


@pytest.mark.unit
class TestGatewayGateCatchesDrift:
    def test_gate_passes_on_the_catalog(self):
        gateway_gate()

    def test_gate_fails_on_a_two_percent_drift(self, monkeypatch):
        monkeypatch.setattr(
            available_models,
            "AVAILABLE_MODELS",
            _catalog_with_input_price_scaled("gpt-4o-mini", 1.02),
        )
        with pytest.raises(AssertionError, match="gpt-4o-mini"):
            gateway_gate()

    def test_gate_allows_a_half_percent_rounding_gap(self, monkeypatch):
        monkeypatch.setattr(
            available_models,
            "AVAILABLE_MODELS",
            _catalog_with_input_price_scaled("gpt-4o-mini", 1.005),
        )
        gateway_gate()


@pytest.mark.unit
class TestNamedModelListPrices:
    @pytest.mark.parametrize(
        ("model_name", "input_rate", "output_rate"),
        [
            ("gpt-4o-mini", 0.15, 0.60),
            ("gpt-4o", 2.50, 10.00),
            ("o3", 2.00, 8.00),
            ("claude-sonnet-5", 2.00, 10.00),
            ("gemini/gemini-3.6-flash", 0.75, 3.75),
            ("command-r-plus", 2.50, 10.00),
            ("command-r-plus-08-2024", 2.50, 10.00),
            ("gpt-6.2-astra", 4.00, 20.00),
            ("claude-mythos-5-2", 8.00, 40.00),
            ("gemini/gemini-4-carbon", 1.25, 10.00),
            ("gemini/gemini-4-hydrogen", 0.50, 3.00),
            ("mistral/mistral-large-latest", 0.70, 2.10),
        ],
    )
    def test_list_price(self, model_name, input_rate, output_rate):
        # List prices in force during 2026 (some Gemini Flash rates change on 1 Jan 2027).
        pricing = get_model_pricing(model_name, at=datetime(2026, 6, 1, tzinfo=UTC))
        assert pricing is not None
        assert pricing["input_per_1M_tokens"] == pytest.approx(input_rate)
        assert pricing["output_per_1M_tokens"] == pytest.approx(output_rate)

    def test_gpt_4o_mini_cost_uses_the_list_price(self):
        result = calculate_total_cost(
            "gpt-4o-mini",
            {"prompt_tokens": 1_000_000, "completion_tokens": 1_000_000},
        )

        assert result["pricing_source"] == "available_models"
        assert result["total_cost"] == pytest.approx(0.75)

    def test_mistral_large_latest_cached_input_uses_its_own_price(self):
        result = calculate_total_cost(
            "mistral/mistral-large-latest",
            {"prompt_tokens": 1_000_000, "cached_input_tokens": 1_000_000},
        )

        assert result["total_cost"] == pytest.approx(0.07)


@pytest.mark.unit
class TestNoCrossVersionPrices:
    def test_grok_4_7_has_its_own_price(self):
        grok_4 = get_model_pricing("xai/grok-4")
        grok_4_7 = get_model_pricing("xai/grok-4.7")

        assert grok_4_7 is not None
        assert grok_4_7["input_per_1M_tokens"] == pytest.approx(2.0)
        assert grok_4_7["output_per_1M_tokens"] == pytest.approx(6.0)
        assert grok_4_7 != grok_4

    @pytest.mark.parametrize("model_name", ["grok-4.9", "xai/grok-4.9"])
    def test_unlisted_newer_version_is_unpriced(self, model_name):
        assert get_model_pricing(model_name) is None

        result = calculate_total_cost(
            model_name, {"prompt_tokens": 1000, "completion_tokens": 500}
        )

        assert result["pricing_source"] == "unknown"
        assert result["total_cost"] is None
