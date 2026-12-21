"""Unit tests for archived model pricing fallback and pricing override units."""

from __future__ import annotations

import json
from pathlib import Path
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


def test_experiment_custom_rate_override_on_archive_only_keeps_legacy_units() -> None:
    with (
        patch.object(otel, "model_cost", {}),
        patch(
            f"{OTEL_MOD}._custom_model_pricing",
            return_value={"input_cost": 1.0, "output_cost": 5.0},
        ),
    ):
        exp_cost = otel.calculate_cost_from_tokens(
            prompt_tokens=1_000,
            completion_tokens=1_000,
            model="claude-2.1",
            organization_id="org-1",
            project_type="experiment",
        )
        obs_cost = otel.calculate_cost_from_tokens(
            prompt_tokens=1_000_000,
            completion_tokens=1_000_000,
            model="claude-2.1",
            organization_id="org-1",
            project_type="observe",
        )

    assert exp_cost == pytest.approx(6.0)
    assert obs_cost == pytest.approx(6.0)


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


def test_archived_model_cost_matches_bundled_collector_model_prices_json() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    prices_path = repo_root / "fi-collector" / "pkg" / "pricing" / "model_prices.json"
    bundled = json.loads(prices_path.read_text(encoding="utf-8"))

    tier_fields = (
        "input_cost_per_token_above_128k_tokens",
        "output_cost_per_token_above_128k_tokens",
    )
    checked = 0
    absent: set[str] = set()
    for model_name, archived in otel._ARCHIVED_MODEL_COST.items():
        if model_name in bundled:
            checked += 1
            live = bundled[model_name]
            assert archived["input_cost_per_token"] == pytest.approx(
                live["input_cost_per_token"]
            ), f"input rate mismatch for {model_name}"
            assert archived["output_cost_per_token"] == pytest.approx(
                live["output_cost_per_token"]
            ), f"output rate mismatch for {model_name}"
            assert archived["litellm_provider"] == live["litellm_provider"], (
                f"provider mismatch for {model_name}"
            )
            for field in tier_fields:
                if field in live:
                    assert field in archived, f"missing {field} for {model_name}"
                    assert archived[field] == pytest.approx(live[field]), (
                        f"{field} mismatch for {model_name}"
                    )
                else:
                    assert field not in archived, f"unexpected {field} for {model_name}"
        else:
            absent.add(model_name)
        if "/" not in model_name and archived.get("litellm_provider"):
            prefixed = f"{archived['litellm_provider']}/{model_name}"
            if prefixed in bundled and prefixed not in otel._ARCHIVED_MODEL_COST:
                live_prefixed = bundled[prefixed]
                assert archived["input_cost_per_token"] == pytest.approx(
                    live_prefixed["input_cost_per_token"]
                ), f"prefixed input rate mismatch for {prefixed}"
                assert archived["output_cost_per_token"] == pytest.approx(
                    live_prefixed["output_cost_per_token"]
                ), f"prefixed output rate mismatch for {prefixed}"
                for field in tier_fields:
                    if field in live_prefixed:
                        assert field in archived, (
                            f"missing {field} for prefixed {prefixed}"
                        )
                        assert archived[field] == pytest.approx(live_prefixed[field]), (
                            f"prefixed {field} mismatch for {prefixed}"
                        )
                    else:
                        assert field not in archived, (
                            f"unexpected {field} for prefixed {prefixed}"
                        )
    assert checked == 30
    assert absent == {
        "claude-3-sonnet-20240229",
        "claude-2.1",
        "claude-2.0",
        "claude-instant-1.2",
    }


def test_archived_gemini_1x_prefix_rates_match_collector() -> None:
    with patch.object(otel, "model_cost", {}):
        gemini_pro = otel.calculate_cost_from_tokens(
            prompt_tokens=100_000,
            completion_tokens=100_000,
            model="gemini/gemini-1.5-pro-001",
        )
        vertex_pro = otel.calculate_cost_from_tokens(
            prompt_tokens=100_000,
            completion_tokens=100_000,
            model="gemini-1.5-pro-001",
        )
        gemini_flash = otel.calculate_cost_from_tokens(
            prompt_tokens=100_000,
            completion_tokens=100_000,
            model="gemini/gemini-1.5-flash-001",
        )
        gemini_10_cost, gemini_10_avail = otel.calculate_cost_with_availability(
            attributes={},
            prompt_tokens=100_000,
            completion_tokens=100_000,
            model="gemini/gemini-1.0-pro",
        )
        gemini_10_001 = otel.calculate_cost_from_tokens(
            prompt_tokens=100_000,
            completion_tokens=100_000,
            model="gemini/gemini-1.0-pro-001",
        )
        vertex_10 = otel.calculate_cost_from_tokens(
            prompt_tokens=100_000,
            completion_tokens=100_000,
            model="vertex_ai-language-models/gemini-1.0-pro",
        )

    assert gemini_pro == pytest.approx(1.40)
    assert vertex_pro == pytest.approx(0.625)
    assert gemini_flash == pytest.approx(0.0375)
    assert gemini_10_cost == 0.0
    assert gemini_10_avail is False
    assert gemini_10_001 == 0.0
    assert vertex_10 == pytest.approx(0.20)


def test_archived_model_fallback_matches_dotted_claude_2_names() -> None:
    with patch.object(otel, "model_cost", {}):
        c21 = otel.calculate_cost_from_tokens(
            prompt_tokens=1000,
            completion_tokens=100,
            model="anthropic/claude-2.1",
        )
        c20 = otel.calculate_cost_from_tokens(
            prompt_tokens=1000,
            completion_tokens=100,
            model="anthropic/claude-2.0",
        )

    assert c21 == pytest.approx(0.0104)
    assert c20 == pytest.approx(0.0104)


def test_archived_gemini_15_above_128k_tier_matches_collector() -> None:
    with patch.object(otel, "model_cost", {}):
        gemini_pro_200k = otel.calculate_cost_from_tokens(
            prompt_tokens=200_000,
            completion_tokens=10_000,
            model="gemini/gemini-1.5-pro-001",
        )
        vertex_pro_200k = otel.calculate_cost_from_tokens(
            prompt_tokens=200_000,
            completion_tokens=10_000,
            model="gemini-1.5-pro-001",
        )
        vertex_pro_prefixed_200k = otel.calculate_cost_from_tokens(
            prompt_tokens=200_000,
            completion_tokens=10_000,
            model="vertex_ai-language-models/gemini-1.5-pro-001",
        )
        vertex_flash_200k = otel.calculate_cost_from_tokens(
            prompt_tokens=200_000,
            completion_tokens=10_000,
            model="gemini-1.5-flash-001",
        )
        gemini_flash_200k = otel.calculate_cost_from_tokens(
            prompt_tokens=200_000,
            completion_tokens=10_000,
            model="gemini/gemini-1.5-flash-001",
        )
        gemini_pro_at_128k = otel.calculate_cost_from_tokens(
            prompt_tokens=128_000,
            completion_tokens=10_000,
            model="gemini/gemini-1.5-pro-001",
        )

    assert gemini_pro_200k == pytest.approx(1.61)
    assert vertex_pro_200k == pytest.approx(0.60)
    assert vertex_pro_prefixed_200k == pytest.approx(0.60)
    assert vertex_flash_200k == pytest.approx(0.206)
    assert gemini_flash_200k == pytest.approx(0.036)
    assert gemini_pro_at_128k == pytest.approx(0.553)
