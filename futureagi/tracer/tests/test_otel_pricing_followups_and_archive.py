"""Unit tests for archived model pricing fallback and pricing override units."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from agentic_eval.core_evals.run_prompt.model_pricing import (
    _find_exact_or_alias_match,
    get_model_pricing,
)
from tracer.utils import otel

OTEL_MOD = "tracer.utils.otel"


def test_archived_model_fallback_prices_dropped_claude_35_haiku() -> None:
    with patch.object(otel, "model_cost", {}):
        cost = otel.calculate_cost_from_tokens(
            prompt_tokens=1000,
            completion_tokens=100,
            model="claude-3-5-haiku-20241022",
        )
        avail_cost, available = otel.calculate_cost_with_availability(
            attributes={},
            prompt_tokens=1000,
            completion_tokens=100,
            model="claude-3-5-haiku-20241022",
        )

    assert cost == pytest.approx(0.0012)
    assert avail_cost == pytest.approx(0.0012)
    assert available is True


def test_archived_model_fallback_supports_provider_prefix_and_dotted_claude() -> None:
    with patch.object(otel, "model_cost", {}):
        matched = otel.calculate_cost_from_tokens(
            prompt_tokens=1000,
            completion_tokens=100,
            model="anthropic/claude-3.5-haiku-20241022",
        )
        wrong_provider = otel.calculate_cost_from_tokens(
            prompt_tokens=1000,
            completion_tokens=100,
            model="openai/claude-3-5-haiku-20241022",
        )

    assert matched == pytest.approx(0.0012)
    assert wrong_provider == 0.0


def test_live_litellm_model_cost_takes_precedence_over_archive() -> None:
    live_entry = {
        "claude-3-5-haiku-20241022": {
            "input_cost_per_token": 0.000002,
            "output_cost_per_token": 0.00001,
            "litellm_provider": "anthropic",
        }
    }
    with (
        patch.object(otel, "model_cost", live_entry),
        patch(f"{OTEL_MOD}.scheduled_rates", return_value=None),
        patch(f"{OTEL_MOD}.cost_per_token", return_value=(0.002, 0.001)) as cpt,
    ):
        cost = otel.calculate_cost_from_tokens(
            prompt_tokens=1000,
            completion_tokens=100,
            model="claude-3-5-haiku-20241022",
        )

    cpt.assert_called_once()
    assert cost == pytest.approx(0.003)


def test_experiment_custom_rate_override_on_provider_alias_uses_per_million() -> None:
    live_entry = {
        "claude-sonnet-4-5": {
            "input_cost_per_token": 0.000003,
            "output_cost_per_token": 0.000015,
            "litellm_provider": "anthropic",
        }
    }
    with (
        patch.object(otel, "model_cost", live_entry),
        patch(
            f"{OTEL_MOD}._custom_model_pricing",
            return_value={"input_cost": 5.0, "output_cost": 25.0},
        ),
    ):
        cost = otel.calculate_cost_from_tokens(
            prompt_tokens=1_000_000,
            completion_tokens=1_000_000,
            model="anthropic/claude-sonnet-4.5",
            organization_id="org-1",
            project_type="experiment",
        )

    assert cost == pytest.approx(30.0)


def test_experiment_custom_rate_override_on_archived_model_uses_per_million() -> None:
    with (
        patch.object(otel, "model_cost", {}),
        patch(
            f"{OTEL_MOD}._custom_model_pricing",
            return_value={"input_cost": 1.0, "output_cost": 5.0},
        ),
    ):
        cost = otel.calculate_cost_from_tokens(
            prompt_tokens=1_000_000,
            completion_tokens=1_000_000,
            model="claude-3-5-haiku-20241022",
            organization_id="org-1",
            project_type="experiment",
        )

    assert cost == pytest.approx(6.0)


def test_standard_azure_opus_5_does_not_match_opus_55_fast_tariff() -> None:
    opus_5 = get_model_pricing("azure_ai/claude-opus-5")
    opus_55 = get_model_pricing("azure_ai/claude-opus-5-5")
    fast = get_model_pricing("azure_ai/claude-opus-5-5-fast")

    assert fast == {
        "input_per_1M_tokens": 8,
        "output_per_1M_tokens": 40,
        "cached_input_per_1M_tokens": 0.4,
    }
    assert opus_5 is not None
    assert opus_5["input_per_1M_tokens"] != 8
    assert opus_55 is not None
    assert opus_55["input_per_1M_tokens"] != 8


def test_openrouter_provider_hint_prefers_router_entry_after_normalization() -> None:
    direct = {
        "model_name": "anthropic/claude-sonnet-5-5",
        "providers": "anthropic",
        "pricing": {"input_per_1M_tokens": 3, "output_per_1M_tokens": 15},
    }
    routed = {
        "model_name": "anthropic/claude-sonnet-5-5",
        "providers": "openrouter",
        "pricing": {"input_per_1M_tokens": 3.3, "output_per_1M_tokens": 16.5},
    }

    with_hint = _find_exact_or_alias_match(
        [direct, routed],
        requested_norm="anthropic/claude-sonnet-5.5",
        provider_hint="openrouter",
    )
    without_hint = _find_exact_or_alias_match(
        [routed, direct],
        requested_norm="anthropic/claude-sonnet-5.5",
        provider_hint=None,
    )

    assert with_hint is routed
    assert without_hint is direct


def test_provider_prefixed_non_claude_uses_live_model_cost_over_archive() -> None:
    live_entry = {
        "o1-mini": {
            "input_cost_per_token": 0.0000011,
            "output_cost_per_token": 0.0000044,
            "litellm_provider": "openai",
        }
    }
    with (
        patch.object(otel, "model_cost", live_entry),
        patch(f"{OTEL_MOD}.scheduled_rates", return_value=None),
        patch(f"{OTEL_MOD}.cost_per_token", return_value=(0.0011, 0.00044)) as cpt,
    ):
        cost = otel.calculate_cost_from_tokens(
            prompt_tokens=1000,
            completion_tokens=100,
            model="openai/o1-mini",
        )

    cpt.assert_called_once_with(
        model="o1-mini", prompt_tokens=1000, completion_tokens=100
    )
    assert cost == pytest.approx(0.00154)
