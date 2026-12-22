"""Character pricing stays on measured counts through formatting."""

from datetime import timedelta
from types import SimpleNamespace

import pytest

from agentic_eval.core_evals.fi_utils.token_count_helper import calculate_total_cost
from agentic_eval.core_evals.run_prompt import model_pricing
from agentic_eval.core_evals.run_prompt.model_pricing import get_model_pricing
from agentic_eval.core_evals.run_prompt.runprompt_handlers.utils.response_formatter import (
    ResponseFormatter,
)

PRICING_LOOKUP = "agentic_eval.core_evals.run_prompt.model_pricing.get_model_pricing"
# A chat row priced per 1k characters on both sides until its token prices start.
CHARACTER_MODEL = "gemini/gemini-2.5-pro"


@pytest.fixture(autouse=True)
def _before_the_token_prices(monkeypatch):
    before = model_pricing.TOKEN_PRICES_FROM - timedelta(days=1)
    monkeypatch.setattr(model_pricing, "_utcnow", lambda: before)


def _capture_unknown_warnings(monkeypatch):
    warnings = []
    monkeypatch.setattr(
        "agentic_eval.core_evals.fi_utils.token_count_helper.logger.warning",
        lambda *args, **kwargs: warnings.append(args[0] if args else ""),
    )
    return warnings


@pytest.mark.parametrize(
    "counts", [{"input_characters": 1000}, {"output_characters": 1000}]
)
def test_partial_character_usage_is_not_billed(counts):
    """A priced side without a measured count stays $0, not a token rate."""
    result = calculate_total_cost(CHARACTER_MODEL, counts)
    assert result["pricing_source"] == "available_models"
    assert result["total_cost"] == 0.0


@pytest.mark.parametrize("rate", ["N/A", None, True, -1, float("inf"), float("nan")])
def test_partial_placeholder_rates_stay_zero(monkeypatch, rate):
    monkeypatch.setattr(
        PRICING_LOOKUP,
        lambda _, at=None: {
            "input_per_1k_characters": 0.007,
            "output_per_1k_characters": rate,
        },
    )
    warnings = _capture_unknown_warnings(monkeypatch)
    result = calculate_total_cost(
        "character-model", {"input_characters": 1000, "output_characters": 1000}
    )
    assert result["pricing_source"] == "available_models"
    assert result["total_cost"] == 0.0
    assert any("Unknown pricing structure" in str(message) for message in warnings)


@pytest.mark.parametrize(
    "pricing",
    [
        {"input_per_1M_tokens": 1, "output_per_1M_tokens": "N/A"},
        {"input_per_minute": "N/A", "other": 1},
        {"input_per_1M_characters": "N/A", "other": 1},
    ],
)
def test_non_numeric_known_shapes_stay_zero(monkeypatch, pricing):
    """Non-numeric rates are unknown units: $0 plus the existing warning."""
    monkeypatch.setattr(PRICING_LOOKUP, lambda _, at=None: pricing)
    warnings = _capture_unknown_warnings(monkeypatch)
    result = calculate_total_cost(
        "placeholder-model", {"prompt_tokens": 1000, "completion_tokens": 500}
    )
    assert result["pricing_source"] == "available_models"
    assert result["total_cost"] == 0.0
    assert any("Unknown pricing structure" in str(message) for message in warnings)


def test_unusable_custom_fallback_stays_zero(monkeypatch):
    """An unknown model with an unusable custom fallback does not invent a token rate."""
    monkeypatch.setattr(PRICING_LOOKUP, lambda _, at=None: None)
    warnings = _capture_unknown_warnings(monkeypatch)
    result = calculate_total_cost(
        "unknown-model",
        {"prompt_tokens": 1000, "completion_tokens": 500},
        fallback_pricing={"per_request": 5},
    )
    assert result["pricing_source"] == "fallback"
    assert result["total_cost"] == 0.0
    assert any("Unknown pricing structure" in str(message) for message in warnings)


@pytest.mark.parametrize(
    "characters",
    [
        {"input_characters": 50000, "output_characters": 10000},
        {"input_characters": 0, "output_characters": 0},
    ],
)
def test_response_formatter_preserves_real_character_counts(characters):
    response = SimpleNamespace(
        model=CHARACTER_MODEL,
        usage=SimpleNamespace(
            prompt_tokens=123, completion_tokens=45, total_tokens=168, **characters
        ),
        choices=[SimpleNamespace(message=SimpleNamespace(content="Synthetic reply"))],
    )
    text, value_info = ResponseFormatter.format_llm_response(
        response, response.model, 0
    )
    assert text == "Synthetic reply"
    metadata = value_info["metadata"]
    assert metadata["usage"]["input_characters"] == characters["input_characters"]
    assert metadata["usage"]["output_characters"] == characters["output_characters"]
    assert metadata["cost"]["pricing_source"] == "available_models"
    pricing = get_model_pricing(CHARACTER_MODEL)
    assert metadata["cost"]["total_cost"] == round(
        round(
            characters["input_characters"] / 1000 * pricing["input_per_1k_characters"],
            6,
        )
        + round(
            characters["output_characters"]
            / 1000
            * pricing["output_per_1k_characters"],
            6,
        ),
        6,
    )


def test_response_formatter_token_only_usage_stays_zero():
    response = SimpleNamespace(
        model=CHARACTER_MODEL,
        usage=SimpleNamespace(
            prompt_tokens=10000, completion_tokens=2000, total_tokens=12000
        ),
        choices=[SimpleNamespace(message=SimpleNamespace(content="Synthetic reply"))],
    )
    _, value_info = ResponseFormatter.format_llm_response(response, response.model, 0)
    metadata = value_info["metadata"]
    assert "input_characters" not in metadata["usage"]
    assert "output_characters" not in metadata["usage"]
    assert metadata["cost"]["pricing_source"] == "available_models"
    assert metadata["cost"]["total_cost"] == 0.0
