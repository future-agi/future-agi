"""Regression tests for ModelConfigs pricing gaps and preview-modality resolution.

Verifies that ModelConfigs entries for Perplexity Sonar Pro, Vertex Gemini 3 Pro
Preview, Vertex Gemini 2.5 Flash / Flash Lite, and Protect resolve to their own
per-token rates without picker drift or modality cross-matching (such as
matching a chat model to a `-preview-tts` row).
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

PUBLIC_MODEL_CONFIG_PRICING: dict[str, tuple[str, dict[str, float]]] = {
    ModelConfigs.INTERNET_SEARCH.model_name: (
        "perplexity/sonar-pro",
        {
            "input_per_1M_tokens": 3.0,
            "output_per_1M_tokens": 15.0,
        },
    ),
    ModelConfigs.VERTEX_GEMINI_3_PRO.model_name: (
        "vertex_ai/gemini-3-pro-preview",
        {
            "input_per_1M_tokens": 2.0,
            "cached_input_per_1M_tokens": 0.2,
            "output_per_1M_tokens": 12.0,
        },
    ),
    ModelConfigs.VERTEX_GEMINI_2_5_FLASH.model_name: (
        "gemini-2.5-flash",
        {
            "input_per_1M_tokens": 0.3,
            "cached_input_per_1M_tokens": 0.03,
            "output_per_1M_tokens": 2.5,
        },
    ),
    ModelConfigs.VERTEX_GEMINI_2_5_FLASH_LITE.model_name: (
        "gemini-2.5-flash-lite",
        {
            "input_per_1M_tokens": 0.1,
            "cached_input_per_1M_tokens": 0.01,
            "output_per_1M_tokens": 0.4,
        },
    ),
}

PROTECT_EXPECTED_RATES = {
    "input_per_1M_tokens": 0.02,
    "output_per_1M_tokens": 0.02,
}


def _per_1m(per_token: float) -> float:
    return float(Decimal(str(per_token)) * 1_000_000)


def _oss_only_model_pricing() -> Any:
    """Load an isolated model_pricing module with OSS catalog only and no ee."""
    catalogue: Any = types.ModuleType("oss_only_catalogue_model_configs")
    catalogue.AVAILABLE_MODELS = OSS_AVAILABLE_MODELS
    spec = importlib.util.spec_from_file_location(
        "model_pricing_oss_only_model_configs",
        RUN_PROMPT_DIR / "model_pricing.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with patch.dict(
        sys.modules,
        {
            "agentic_eval.core_evals.run_prompt.available_models": catalogue,
            "ee.prompts.additional_models": None,
        },
    ):
        spec.loader.exec_module(module)
    return module


@pytest.mark.unit
class TestModelConfigsPricing:
    @pytest.mark.parametrize(
        ("model_name", "db_key_and_rates"),
        list(PUBLIC_MODEL_CONFIG_PRICING.items()),
    )
    @pytest.mark.parametrize("at", [LAST_2026, FIRST_2027], ids=["2026", "2027"])
    def test_public_model_configs_price_through_own_row(
        self, model_name, db_key_and_rates, at
    ):
        _, expected_rates = db_key_and_rates
        info = _resolve_model_info(model_name, _PRICING_MODELS)
        assert info is not None, f"{model_name} did not resolve"
        assert info["model_name"] == model_name
        assert get_model_pricing(model_name, at=at) == expected_rates

        cost = calculate_total_cost(
            model_name,
            {"prompt_tokens": 1_000_000, "completion_tokens": 500_000},
            at=at,
        )
        expected_prompt = round(expected_rates["input_per_1M_tokens"], 6)
        expected_completion = round(0.5 * expected_rates["output_per_1M_tokens"], 6)
        assert cost == {
            "total_cost": round(expected_prompt + expected_completion, 6),
            "prompt_cost": expected_prompt,
            "completion_cost": expected_completion,
            "pricing_source": "available_models",
        }

    @pytest.mark.parametrize(
        ("model_name", "db_key_and_rates"),
        list(PUBLIC_MODEL_CONFIG_PRICING.items()),
    )
    def test_public_model_configs_price_in_oss_only_mode(
        self, model_name, db_key_and_rates
    ):
        _, expected_rates = db_key_and_rates
        oss_pricing = _oss_only_model_pricing()
        assert oss_pricing.get_model_pricing(model_name, at=FIRST_2027) == (
            expected_rates
        )

    @pytest.mark.parametrize(
        "model_name",
        [
            ModelConfigs.VERTEX_GEMINI_3_PRO.model_name,
            ModelConfigs.VERTEX_GEMINI_2_5_FLASH.model_name,
            ModelConfigs.VERTEX_GEMINI_2_5_FLASH_LITE.model_name,
        ],
    )
    def test_cached_input_tokens_use_cached_rate(self, model_name):
        _, expected_rates = PUBLIC_MODEL_CONFIG_PRICING[model_name]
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

    @pytest.mark.parametrize(
        "db_path",
        [GATEWAY_LITELLM_DB, COLLECTOR_PRICES_DB],
        ids=["gateway-litellm", "collector-model-prices"],
    )
    def test_public_rates_match_repo_price_databases(self, db_path):
        assert db_path.is_file(), f"missing {db_path}"
        db = json.loads(db_path.read_text())
        for model_name, (db_key, expected_rates) in PUBLIC_MODEL_CONFIG_PRICING.items():
            row = db[db_key]
            from_db = {
                "input_per_1M_tokens": _per_1m(row["input_cost_per_token"]),
                "output_per_1M_tokens": _per_1m(row["output_cost_per_token"]),
            }
            if "cached_input_per_1M_tokens" in expected_rates:
                from_db["cached_input_per_1M_tokens"] = _per_1m(
                    row["cache_read_input_token_cost"]
                )
            assert expected_rates == from_db, model_name

    @pytest.mark.requires_ee
    def test_protect_prices_at_standard_protect_rate_in_ee(self):
        info = _resolve_model_info(ModelConfigs.PROTECT.model_name, _PRICING_MODELS)
        assert info is not None
        assert info["model_name"] == "protect"
        assert get_model_pricing("protect", at=FIRST_2027) == PROTECT_EXPECTED_RATES
        assert get_model_pricing("protect", at=FIRST_2027) == get_model_pricing(
            "protect_toxicity", at=FIRST_2027
        )

        cost = calculate_total_cost(
            "protect",
            {"prompt_tokens": 1_000_000, "completion_tokens": 500_000},
            at=FIRST_2027,
        )
        assert cost == {
            "total_cost": 0.03,
            "prompt_cost": 0.02,
            "completion_cost": 0.01,
            "pricing_source": "available_models",
        }

    def test_protect_stays_excluded_from_oss_only_pricing(self):
        oss_pricing = _oss_only_model_pricing()
        assert oss_pricing.get_model_pricing("protect", at=FIRST_2027) is None

    def test_preview_tts_never_matches_a_base_chat_model(self):
        # Even without an exact base row, `-preview-tts` and `-exp-image-generation`
        # are distinct modalities, not dated snapshots of a chat model.
        catalog = [
            {
                "model_name": "vertex_ai/gemini-9-test-preview-tts",
                "providers": "vertex_ai",
                "mode": "tts",
                "pricing": {"input_per_1M_tokens": 0.5, "output_per_1M_tokens": 10.0},
            },
            {
                "model_name": "vertex_ai/gemini-9-test-exp-image-generation",
                "providers": "vertex_ai",
                "mode": "image_generation",
                "pricing": {"per_image": 0.04},
            },
        ]
        assert _resolve_model_info("vertex_ai/gemini-9-test", catalog) is None

        # Dated preview snapshots (MM-DD and MM-YYYY) still resolve cleanly.
        for dated_name in (
            "vertex_ai/gemini-9-test-preview-05-20",
            "vertex_ai/gemini-9-test-preview-09-2025",
        ):
            dated_catalog = [
                {
                    "model_name": dated_name,
                    "providers": "vertex_ai",
                    "mode": "chat",
                    "pricing": {
                        "input_per_1M_tokens": 0.35,
                        "output_per_1M_tokens": 1.05,
                    },
                },
            ]
            resolved = _resolve_model_info("vertex_ai/gemini-9-test", dated_catalog)
            assert resolved is not None
            assert resolved["model_name"] == dated_name

    def test_vertex_gemini_2_5_pro_does_not_map_to_tts_in_oss_only_mode(self):
        oss_pricing = _oss_only_model_pricing()
        info = oss_pricing._resolve_model_info(
            "vertex_ai/gemini-2.5-pro", oss_pricing._PRICING_MODELS
        )
        assert info is not None
        assert info["model_name"] != "vertex_ai/gemini-2.5-pro-preview-tts"

    def test_added_rows_do_not_appear_in_pickers(self):
        catalog_names = {
            m.get("model_name") for m in AVAILABLE_MODELS if isinstance(m, dict)
        }
        listed_names = set(list_available_models())
        for hidden in (*PUBLIC_MODEL_CONFIG_PRICING, "protect"):
            assert hidden not in catalog_names
            assert hidden not in listed_names

    def test_existing_gemini_2_5_and_protect_rows_stay_intact(self):
        for name in (
            "gemini/gemini-2.5-flash",
            "gemini/gemini-2.5-flash-lite",
            "gemini/gemini-2.5-pro",
            "vertex_ai/gemini-2.5-flash-preview-tts",
            "vertex_ai/gemini-2.5-pro-preview-tts",
            "vertex_ai/gemini-2.5-flash-preview-05-20",
        ):
            info = _resolve_model_info(name, _PRICING_MODELS)
            assert info is not None
            assert info["model_name"] == name

    @pytest.mark.requires_ee
    def test_existing_ee_protect_rows_stay_intact(self):
        for name in (
            "protect_toxicity",
            "protect_bias",
            "protect_privacy",
            "protect_prompt_injection",
            "protect_flash",
        ):
            info = _resolve_model_info(name, _PRICING_MODELS)
            assert info is not None
            assert info["model_name"] == name
        assert get_model_pricing("protect-unknown", at=FIRST_2027) is None
