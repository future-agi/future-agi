"""Regression tests for placeholder pricing detection, embedding/multimodal pricing,
optional usage parsing, and gateway log ingestion unit forwarding."""

from __future__ import annotations

import pytest

from agentic_eval.core_evals.fi_utils.token_count_helper import (
    calculate_total_cost,
    optional_audio_seconds,
    optional_usage_count,
)
from agentic_eval.core_evals.run_prompt.model_pricing import _has_numeric_pricing


@pytest.mark.unit
@pytest.mark.parametrize(
    ("pricing", "expected"),
    [
        ({}, False),
        ({"details": "Varies by deployment"}, False),
        ({"per_1M_tokens": "pay-per-token"}, False),
        ({"per_image": "N/A"}, False),
        ({"input_per_1M_tokens": True}, False),
        ({"input_per_1M_tokens": None}, False),
        ({"input_per_1M_tokens": float("nan")}, False),
        ({"input_per_1M_tokens": float("inf")}, False),
        ({"input_per_1M_tokens": 0}, True),
        ({"input_per_1M_tokens": 0.0, "output_per_1M_tokens": 0.0}, True),
        ({"input_per_1M_tokens": 0.02}, True),
        ({"input_per_1k_characters": 0.007, "output_per_1k_characters": "N/A"}, True),
    ],
)
def test_has_numeric_pricing(pricing, expected):
    assert _has_numeric_pricing(pricing) is expected


@pytest.mark.unit
@pytest.mark.parametrize(
    ("model_name", "tokens", "expected_cost"),
    [
        ("text-embedding-3-small", 1_000_000, 0.02),
        ("text-embedding-3-large", 1_000_000, 0.13),
        ("embed-english-v3.0", 500_000, 0.05),
    ],
)
def test_embedding_models_without_output_rate_are_priced(
    model_name, tokens, expected_cost
):
    result = calculate_total_cost(
        model_name, {"prompt_tokens": tokens, "completion_tokens": 0}
    )
    assert result["pricing_source"] == "available_models"
    assert result["prompt_cost"] == pytest.approx(expected_cost)
    assert result["completion_cost"] == 0.0
    assert result["total_cost"] == pytest.approx(expected_cost)


@pytest.mark.unit
def test_multimodal_embedding_prices_tokens_and_input_images():
    result = calculate_total_cost(
        "amazon.titan-embed-image-v1",
        {"prompt_tokens": 1_000_000, "num_images": 100},
    )
    assert result["pricing_source"] == "available_models"
    assert result["prompt_cost"] == pytest.approx(0.8 + 0.006)
    assert result["total_cost"] == pytest.approx(0.806)


@pytest.mark.unit
def test_image_input_per_image_alias_is_priced(monkeypatch):
    from agentic_eval.core_evals.run_prompt.available_models import (
        OSS_AVAILABLE_MODELS,
    )

    catalog_entry = next(
        model
        for model in OSS_AVAILABLE_MODELS
        if model.get("model_name")
        == "vertex_ai/meta/llama-3.2-90b-vision-instruct-maas"
    )
    monkeypatch.setattr(
        "agentic_eval.core_evals.run_prompt.model_pricing.get_model_pricing",
        lambda _name, at=None: dict(catalog_entry["pricing"]),
    )
    result = calculate_total_cost(
        "vertex_ai/meta/llama-3.2-90b-vision-instruct-maas",
        {"prompt_tokens": 100, "completion_tokens": 50, "num_images": 3},
    )
    assert result["pricing_source"] == "available_models"
    assert result["total_cost"] == pytest.approx(0.006)


@pytest.mark.unit
def test_placeholder_image_model_uses_default_image_fallback_for_image_usage():
    result = calculate_total_cost(
        "vertex_ai/imagegeneration@006", {"images_generated": 2}
    )
    assert result["pricing_source"] == "default"
    assert result["total_cost"] > 0.0


@pytest.mark.unit
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (0, 0),
        ("0", 0),
        (5, 5),
        ("42", 42),
        (3.0, 3),
        (3.5, None),
        (-1, None),
        (True, None),
        (False, None),
        (None, None),
        ("abc", None),
        (float("inf"), None),
        (float("nan"), None),
    ],
)
def test_optional_usage_count(raw, expected):
    assert optional_usage_count(raw) == expected


@pytest.mark.unit
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (0, 0.0),
        (12.5, 12.5),
        ("30", 30.0),
        (-0.1, None),
        (True, None),
        (None, None),
        ("bad", None),
        (float("inf"), None),
        (float("nan"), None),
    ],
)
def test_optional_audio_seconds(raw, expected):
    assert optional_audio_seconds(raw) == expected


@pytest.mark.unit
def test_log_ingestion_computes_embedding_and_multimodal_cost():
    from agentcc.services.log_ingestion import _compute_cost

    emb_cost = _compute_cost(
        {
            "model": "text-embedding-3-small",
            "prompt_tokens": 1_000_000,
            "completion_tokens": 0,
            "metadata": {},
        }
    )
    assert emb_cost == pytest.approx(0.02)

    mm_cost = _compute_cost(
        {
            "model": "amazon.titan-embed-image-v1",
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "metadata": {"num_images": 100},
        }
    )
    assert mm_cost == pytest.approx(0.006)
