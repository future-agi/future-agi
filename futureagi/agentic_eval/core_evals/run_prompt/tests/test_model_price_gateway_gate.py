"""Regression tests for the FA model price table (OME-1597).

- The all-row gateway gate in test_model_pricing.py must fail on a real drift.
- Named models carry the provider list price.
- A newer model version never inherits an older version's price.
"""

import copy
from datetime import UTC, datetime

import pytest

from agentic_eval.core.utils.reasoning_capabilities import (
    get_model_reasoning_capabilities,
)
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
            ("gpt-6.2-astra", 8.00, 40.00),
            ("claude-mythos-5-2", 8.00, 40.00),
            ("gemini/gemini-4-carbon", 1.25, 10.00),
            ("gemini/gemini-4-hydrogen", 0.50, 3.00),
            ("mistral/mistral-large-latest", 0.70, 2.10),
            ("gpt-6.3-astra", 8.00, 40.00),
            ("gpt-6-cyber", 20.00, 100.00),
            ("gpt-6-rosalind", 10.00, 50.00),
            ("claude-opus-5-6", 4.00, 20.00),
            ("claude-sonnet-5-6", 2.00, 10.00),
            ("gemini/gemini-helium", 1.50, 7.50),
            ("vertex_ai/gemini-helium", 1.50, 7.50),
            ("vertex_ai/gemini-3.8-flash", 0.75, 3.75),
            ("mistral/mistral-5-flash", 0.21, 0.60),
            ("mistral/mistral-5-nano", 0.105, 0.30),
            ("mistral/magistral-medium-latest", 1.50, 7.50),
            ("mistral/magistral-small-latest", 0.15, 0.60),
            ("command-a-03-2025", 2.50, 10.00),
            ("openrouter/qwen/qwen3.8-max", 2.00, 6.00),
            ("openrouter/z-ai/glm-5.3", 1.40, 4.40),
            ("openrouter/z-ai/glm-5.3-flash", 0.075, 0.25),
            ("openrouter/z-ai/glm-5.2", 0.966, 3.036),
            ("openrouter/z-ai/glm-5", 0.60, 1.92),
            ("openrouter/minimax/minimax-m3", 0.30, 1.20),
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


@pytest.mark.unit
class TestFrontierCatalogAdditions:
    def test_no_duplicate_model_names_in_oss_catalog(self):
        names = [
            row["model_name"]
            for row in available_models.OSS_AVAILABLE_MODELS
            if isinstance(row, dict) and "model_name" in row
        ]
        assert len(names) == len(set(names))

    def test_responses_only_models_are_not_listed_as_chat(self):
        chat_names = {
            row["model_name"]
            for row in available_models.AVAILABLE_MODELS
            if isinstance(row, dict) and row.get("mode") == "chat"
        }
        assert "gpt-6.2-cyber" not in chat_names
        assert "gpt-6.3-astra-healthcare" not in chat_names

    def test_qwen3_8_27b_openrouter_pricing_is_not_shadowed_by_direct_provider(self):
        # OpenRouter bare/prefixed qwen/qwen3.8-27b must keep its OpenRouter rate (/opt/homebrew/bin/zsh.42/.00).
        for model_name in ("qwen/qwen3.8-27b", "openrouter/qwen/qwen3.8-27b"):
            pricing = get_model_pricing(model_name)
            assert pricing is not None
            assert pricing["input_per_1M_tokens"] == pytest.approx(0.42)
            assert pricing["output_per_1M_tokens"] == pytest.approx(3.00)

    def test_newest_flagships_appear_at_top_of_provider_chat_sections(self):
        def _chat_names_for(provider: str) -> list[str]:
            return [
                row["model_name"]
                for row in available_models.AVAILABLE_MODELS
                if isinstance(row, dict)
                and row.get("providers") == provider
                and row.get("mode") == "chat"
            ]

        assert _chat_names_for("openai")[0] == "gpt-6.3-astra"
        assert _chat_names_for("anthropic")[:2] == [
            "claude-opus-5-6",
            "claude-sonnet-5-6",
        ]
        assert _chat_names_for("gemini")[0] == "gemini/gemini-helium"
        assert _chat_names_for("vertex_ai")[0] == "vertex_ai/gemini-helium"
        assert _chat_names_for("mistral")[:3] == [
            "mistral/mistral-5-flash",
            "mistral/mistral-5-nano",
            "mistral/mistral-large-4-0",
        ]

    @pytest.mark.parametrize(
        ("model_name", "cached_rate"),
        [
            ("gpt-6.3-astra", 0.4),
            ("gpt-6-cyber", 2.0),
            ("gpt-6-rosalind", 1.0),
            ("claude-opus-5-6", 0.2),
            ("claude-sonnet-5-6", 0.1),
            ("gemini/gemini-helium", 0.075),
            ("vertex_ai/gemini-helium", 0.075),
            ("vertex_ai/gemini-3.8-flash", 0.075),
            ("mistral/mistral-5-flash", 0.025),
            ("mistral/mistral-5-nano", 0.0125),
            ("mistral/magistral-medium-latest", 0.15),
            ("mistral/magistral-small-latest", 0.015),
            ("openrouter/qwen/qwen3.8-max", 0.25),
            ("openrouter/z-ai/glm-5.3", 0.14),
            ("openrouter/z-ai/glm-5.3-flash", 0.015),
            ("openrouter/z-ai/glm-5.2", 0.1932),
            ("openrouter/minimax/minimax-m3", 0.06),
        ],
    )
    def test_cached_input_pricing_is_billed_at_cached_rate(
        self, model_name, cached_rate
    ):
        result = calculate_total_cost(
            model_name,
            {
                "prompt_tokens": 1_000_000,
                "cached_input_tokens": 1_000_000,
                "completion_tokens": 0,
            },
            at=datetime(2026, 6, 1, tzinfo=UTC),
        )
        assert result["pricing_source"] == "available_models"
        assert result["total_cost"] == pytest.approx(cached_rate)

    @pytest.mark.parametrize(
        ("model_name", "provider", "expected_levels"),
        [
            ("gpt-6.3-astra", "openai", ["low", "medium", "high", "xhigh", "max"]),
            ("gpt-6-cyber", "openai", ["low", "medium", "high", "xhigh", "max"]),
            (
                "gpt-6-rosalind",
                "openai",
                ["low", "medium", "high", "xhigh", "max"],
            ),
            (
                "claude-opus-5-6",
                "anthropic",
                ["low", "medium", "high", "xhigh", "max"],
            ),
            (
                "claude-sonnet-5-6",
                "anthropic",
                ["low", "medium", "high", "xhigh", "max"],
            ),
            (
                "gemini/gemini-helium",
                "gemini",
                ["minimal", "low", "medium", "high", "xhigh"],
            ),
            (
                "vertex_ai/gemini-helium",
                "vertex_ai",
                ["minimal", "low", "medium", "high", "xhigh"],
            ),
            (
                "vertex_ai/gemini-3.8-flash",
                "vertex_ai",
                ["low", "medium", "high"],
            ),
            (
                "mistral/mistral-5-flash",
                "mistral",
                ["none", "low", "medium", "high"],
            ),
            (
                "mistral/mistral-5-nano",
                "mistral",
                ["none", "low", "medium", "high"],
            ),
            (
                "mistral/magistral-medium-latest",
                "mistral",
                ["none", "low", "medium", "high"],
            ),
            (
                "mistral/magistral-small-latest",
                "mistral",
                ["none", "low", "medium", "high"],
            ),
            (
                "openrouter/qwen/qwen3.8-max",
                "openrouter",
                ["none", "low", "medium", "high"],
            ),
        ],
    )
    def test_frontier_reasoning_capabilities(
        self, model_name, provider, expected_levels
    ):
        supported, levels = get_model_reasoning_capabilities(
            model_name, provider=provider, mode="chat"
        )
        assert supported is True
        assert levels == expected_levels
