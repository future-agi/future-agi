"""Platform-fixed models used by simulate readers and synthetic-data fallbacks
must resolve to verified catalogue pricing on both sides of 2027-01-01T00:00:00Z.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import types
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from agentic_eval.core.utils.model_config import ModelConfigs
from agentic_eval.core_evals.fi_utils.token_count_helper import calculate_total_cost
from agentic_eval.core_evals.run_prompt.available_models import (
    AVAILABLE_MODELS,
    OSS_AVAILABLE_MODELS,
)
from agentic_eval.core_evals.run_prompt.model_pricing import (
    _PRICING_MODELS,
    _resolve_model_info,
    get_model_pricing,
    list_available_models,
)

RUN_PROMPT_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = Path(__file__).resolve().parents[5]
GATEWAY_LITELLM_DB = (
    REPO_ROOT / "agentcc-gateway" / "internal" / "modeldb" / "litellm.json"
)
COLLECTOR_PRICES_DB = (
    REPO_ROOT / "fi-collector" / "pkg" / "pricing" / "model_prices.json"
)

LAST_2026 = datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)
FIRST_2027 = datetime(2027, 1, 1, 0, 0, 0, tzinfo=UTC)

# Every model chosen directly by platform code in simulate activities,
# scenario graph generation, synthetic-data fallbacks, and LLM final fallback.
PLATFORM_FIXED_MODELS = (
    "vertex_ai/gemini-3.7-flash",
    "vertex_ai/gemini-3.5-flash-lite",
    "vertex_ai/gemini-3.1-flash-lite",
    "openrouter/openai/gpt-4o-mini",
    "gpt-4o-mini",
    "anthropic/claude-sonnet-4-20250514",
    "gpt-5.1",
    "anthropic.claude-3-5-sonnet-20240620-v1:0",
)

ADDED_PRICING_ONLY_MODELS = {
    "anthropic/claude-sonnet-4-20250514": (
        "claude-sonnet-4-20250514",
        {
            "input_per_1M_tokens": 3.0,
            "cached_input_per_1M_tokens": 0.3,
            "output_per_1M_tokens": 15.0,
        },
    ),
    "gpt-5.1": (
        "gpt-5.1",
        {
            "input_per_1M_tokens": 1.25,
            "cached_input_per_1M_tokens": 0.125,
            "output_per_1M_tokens": 10.0,
        },
    ),
    "anthropic.claude-3-5-sonnet-20240620-v1:0": (
        "anthropic.claude-3-5-sonnet-20240620-v1:0",
        {
            "input_per_1M_tokens": 3.0,
            "cached_input_per_1M_tokens": 0.3,
            "output_per_1M_tokens": 15.0,
        },
    ),
}


def _per_1m(per_token: float) -> float:
    return float(Decimal(str(per_token)) * 1_000_000)


def _oss_only_model_pricing() -> Any:
    """Load an isolated model_pricing module over OSS_AVAILABLE_MODELS only."""
    catalogue: Any = types.ModuleType("oss_only_catalogue")
    from agentic_eval.core_evals.run_prompt.available_models import RETIRED_MODELS

    catalogue.AVAILABLE_MODELS = OSS_AVAILABLE_MODELS
    catalogue.RETIRED_MODELS = RETIRED_MODELS
    spec = importlib.util.spec_from_file_location(
        "model_pricing_oss_only_platform_check",
        RUN_PROMPT_DIR / "model_pricing.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with patch.dict(
        sys.modules,
        {"agentic_eval.core_evals.run_prompt.available_models": catalogue},
    ):
        spec.loader.exec_module(module)
    return module


@pytest.mark.unit
class TestPlatformFixedModelPricing:
    @pytest.mark.parametrize("model_name", PLATFORM_FIXED_MODELS)
    @pytest.mark.parametrize("at", [LAST_2026, FIRST_2027], ids=["2026", "2027"])
    def test_every_platform_fixed_model_prices_through_catalogue(self, model_name, at):
        pricing = get_model_pricing(model_name, at=at)
        assert pricing is not None, f"{model_name} has no pricing at {at.isoformat()}"
        assert pricing["input_per_1M_tokens"] > 0
        assert pricing["output_per_1M_tokens"] > 0

        cost = calculate_total_cost(
            model_name,
            {"prompt_tokens": 1_000, "completion_tokens": 500},
            at=at,
        )
        assert cost["pricing_source"] == "available_models"
        assert cost["total_cost"] is not None and cost["total_cost"] > 0
        assert cost["prompt_cost"] is not None and cost["prompt_cost"] > 0
        assert cost["completion_cost"] is not None and cost["completion_cost"] > 0

    @pytest.mark.parametrize("model_name", PLATFORM_FIXED_MODELS)
    @pytest.mark.parametrize("at", [LAST_2026, FIRST_2027], ids=["2026", "2027"])
    def test_every_platform_fixed_model_prices_in_oss_only_mode(self, model_name, at):
        oss_pricing = _oss_only_model_pricing()
        pricing = oss_pricing.get_model_pricing(model_name, at=at)
        assert pricing is not None, (
            f"{model_name} unpriced without ee at {at.isoformat()}"
        )
        assert pricing["input_per_1M_tokens"] > 0
        assert pricing["output_per_1M_tokens"] > 0

    def test_model_configs_constants_match_checked_list(self):
        configured = {
            ModelConfigs.VERTEX_GEMINI_3_7_FLASH.model_name,
            ModelConfigs.VERTEX_GEMINI_3_5_FLASH_LITE.model_name,
            ModelConfigs.VERTEX_GEMINI_3_1_FLASH_LITE.model_name,
            ModelConfigs.OPENAI_GPT_5_1.model_name,
            ModelConfigs.CLAUDE_3_5_SONNET.model_name,
        }
        assert configured.issubset(PLATFORM_FIXED_MODELS)

    @pytest.mark.requires_ee
    def test_synthetic_data_fallback_provider_specs_are_all_priced(self):
        from ee.agenthub.synthetic_data_agent.provider_resolver import (
            FALLBACK_PROVIDER_SPECS,
        )

        assert FALLBACK_PROVIDER_SPECS
        for provider, model_name, _, _ in FALLBACK_PROVIDER_SPECS:
            assert model_name in PLATFORM_FIXED_MODELS, (
                f"fallback model {model_name!r} for {provider!r} missing from test list"
            )
            for at in (LAST_2026, FIRST_2027):
                cost = calculate_total_cost(
                    model_name,
                    {"prompt_tokens": 1_000, "completion_tokens": 500},
                    at=at,
                )
                assert cost["pricing_source"] == "available_models", model_name
                assert cost["total_cost"] is not None and cost["total_cost"] > 0

    @pytest.mark.parametrize(
        ("model_name", "expected_entry_and_rates"),
        list(ADDED_PRICING_ONLY_MODELS.items()),
    )
    def test_added_pricing_only_rows_exact_rates_and_cached_cost(
        self, model_name, expected_entry_and_rates
    ):
        db_key, expected_rates = expected_entry_and_rates
        for at in (LAST_2026, FIRST_2027):
            assert get_model_pricing(model_name, at=at) == expected_rates

        cost = calculate_total_cost(
            model_name,
            {
                "prompt_tokens": 1_000_000,
                "cached_input_tokens": 400_000,
                "completion_tokens": 500_000,
            },
            at=FIRST_2027,
        )
        expected_prompt = round(
            0.6 * expected_rates["input_per_1M_tokens"]
            + 0.4 * expected_rates["cached_input_per_1M_tokens"],
            6,
        )
        expected_completion = round(0.5 * expected_rates["output_per_1M_tokens"], 6)
        assert cost == {
            "total_cost": round(expected_prompt + expected_completion, 6),
            "prompt_cost": expected_prompt,
            "completion_cost": expected_completion,
            "pricing_source": "available_models",
        }
        info = _resolve_model_info(model_name, _PRICING_MODELS)
        assert info is not None
        assert info["model_name"] == db_key

    @pytest.mark.parametrize(
        ("alias", "canonical"),
        [
            ("openai/gpt-5.1", "gpt-5.1"),
            ("claude-sonnet-4-20250514", "anthropic/claude-sonnet-4-20250514"),
        ],
    )
    def test_provider_aliases_match_canonical_rates(self, alias, canonical):
        canonical_pricing = get_model_pricing(canonical, at=FIRST_2027)
        assert canonical_pricing is not None
        assert get_model_pricing(alias, at=FIRST_2027) == canonical_pricing

    @pytest.mark.parametrize(
        "db_path",
        [GATEWAY_LITELLM_DB, COLLECTOR_PRICES_DB],
        ids=["gateway-litellm", "collector-model-prices"],
    )
    def test_added_rates_match_repo_price_databases(self, db_path):
        assert db_path.is_file(), f"missing {db_path}"

        db = json.loads(db_path.read_text())
        for model_name, (db_key, expected_rates) in ADDED_PRICING_ONLY_MODELS.items():
            row = db[db_key]
            assert expected_rates == {
                "input_per_1M_tokens": _per_1m(row["input_cost_per_token"]),
                "cached_input_per_1M_tokens": _per_1m(
                    row["cache_read_input_token_cost"]
                ),
                "output_per_1M_tokens": _per_1m(row["output_cost_per_token"]),
            }, model_name

    def test_2027_schedule_updates_gemini_37_without_changing_other_fixed_models(self):
        before_37 = get_model_pricing("vertex_ai/gemini-3.7-flash", at=LAST_2026)
        after_37 = get_model_pricing("vertex_ai/gemini-3.7-flash", at=FIRST_2027)
        assert before_37 == {
            "input_per_1M_tokens": 0.75,
            "cached_input_per_1M_tokens": 0.075,
            "output_per_1M_tokens": 3.75,
        }
        assert after_37 == {
            "input_per_1M_tokens": 1.5,
            "cached_input_per_1M_tokens": 0.15,
            "output_per_1M_tokens": 7.5,
        }

        for model_name in PLATFORM_FIXED_MODELS:
            if model_name == "vertex_ai/gemini-3.7-flash":
                continue
            before = get_model_pricing(model_name, at=LAST_2026)
            after = get_model_pricing(model_name, at=FIRST_2027)
            assert before is not None, model_name
            assert before == after, model_name

    def test_pricing_only_models_do_not_appear_in_pickers(self):
        catalog_names = {
            m.get("model_name") for m in AVAILABLE_MODELS if isinstance(m, dict)
        }
        listed_names = set(list_available_models())
        for hidden in (
            "gpt-5.1",
            "claude-sonnet-4-20250514",
            "anthropic/claude-sonnet-4-20250514",
            "anthropic.claude-3-5-sonnet-20240620-v1:0",
        ):
            assert hidden not in catalog_names
            assert hidden not in listed_names

    @pytest.mark.parametrize("unpriced_variant", ["gpt-5.1-mini", "gpt-5.2"])
    def test_gpt_5_1_row_does_not_bleed_into_other_gpt_5_variants(
        self, unpriced_variant
    ):
        assert get_model_pricing(unpriced_variant, at=FIRST_2027) is None
        cost = calculate_total_cost(
            unpriced_variant,
            {"prompt_tokens": 1_000, "completion_tokens": 500},
            at=FIRST_2027,
        )
        assert cost["pricing_source"] == "unknown"
        assert cost["total_cost"] is None

    def test_existing_claude_sonnet_rows_keep_their_own_resolution(self):
        sonnet_45 = _resolve_model_info("claude-sonnet-4-5-20250929", _PRICING_MODELS)
        assert sonnet_45 is not None
        assert sonnet_45["model_name"] == "claude-sonnet-4-5-20250929"

        sonnet_35_v2 = _resolve_model_info(
            "anthropic.claude-3-5-sonnet-20241022-v2:0", _PRICING_MODELS
        )
        assert sonnet_35_v2 is not None
        assert sonnet_35_v2["model_name"] == "anthropic.claude-3-5-sonnet-20241022-v2:0"

    @pytest.mark.requires_ee
    def test_existing_ee_claude_sonnet_row_keeps_its_own_resolution(self):
        us_sonnet_4 = _resolve_model_info(
            "us.anthropic.claude-sonnet-4-20250514", _PRICING_MODELS
        )
        assert us_sonnet_4 is not None
        assert us_sonnet_4["model_name"] == "us.anthropic.claude-sonnet-4-20250514"
