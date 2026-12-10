"""Regression tests for C1003 (AVAILABLE_MODELS flagship refresh, dead OpenRouter
pruning, retired picker hiding with historical pricing preservation, org-aware
gateway discovery across direct providers) and C0869 (custom-model credential
validation + credential_provider propagation).
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from agentic_eval.core_evals.fi_utils.token_count_helper import calculate_total_cost
from agentic_eval.core_evals.run_prompt import available_models as catalog_mod
from agentic_eval.core_evals.run_prompt.available_models import AVAILABLE_MODELS
from agentic_eval.core_evals.run_prompt.litellm_models import (
    RETIRED_MODEL_IDS,
    InvalidCustomModelKeyError,
    LiteLLMModelManager,
    ModelNotInCatalog,
)
from agentic_eval.core_evals.run_prompt.model_pricing import (
    get_model_info,
    get_model_pricing,
)
from model_hub.services import gateway_provider_keys
from model_hub.utils.llm_providers import get_provider_for_model, is_model_in_catalog
from simulate.utils.llm import litellm_credential_kwargs

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# 1. Flagship family coverage & exact pricing (no wrong fuzzy matches)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("model_id", "expected_provider", "expected_in", "expected_out"),
    [
        # Anthropic flagships
        ("claude-opus-5-5", "anthropic", 4.0, 20.0),
        ("claude-sonnet-5-5", "anthropic", 2.0, 10.0),
        ("claude-haiku-5-5", "anthropic", 0.1, 0.5),
        ("claude-sonnet-5", "anthropic", 2.0, 10.0),
        ("claude-fable-5-2", "anthropic", 8.0, 40.0),
        ("claude-fable-5-1", "anthropic", 10.0, 50.0),
        ("claude-fable-5", "anthropic", 10.0, 50.0),
        ("claude-mythos-5-2", "anthropic", 8.0, 40.0),
        ("claude-mythos-5-1", "anthropic", 10.0, 50.0),
        ("claude-mythos-5", "anthropic", 10.0, 50.0),
        # OpenAI flagships
        ("gpt-6.2-astra", "openai", 8.0, 40.0),
        ("gpt-6.2-astra-pro", "openai", 8.0, 40.0),
        ("gpt-6.2-sol", "openai", 2.0, 10.0),
        ("gpt-6.2-sol-pro", "openai", 2.0, 10.0),
        ("gpt-6.1-sol", "openai", 2.0, 10.0),
        ("gpt-6.1-terra", "openai", 1.0, 5.0),
        ("gpt-6-astra", "openai", 10.0, 50.0),
        ("gpt-6-sol", "openai", 2.0, 10.0),
        ("gpt-6-luna", "openai", 0.1, 0.5),
        ("gpt-5.6-cyber", "openai", 12.5, 75.0),
        ("gpt-5.6-sol", "openai", 5.0, 30.0),
        ("gpt-5.6-terra", "openai", 2.0, 12.0),
        ("gpt-5.6-luna", "openai", 0.2, 1.2),
        ("o3", "openai", 2.0, 8.0),
        # Google Gemini & Vertex AI flagships
        ("gemini/gemini-4-carbon", "gemini", 4.0, 20.0),
        ("gemini/gemini-4-neon", "gemini", 3.0, 15.0),
        ("gemini/gemini-4-hydrogen", "gemini", 1.5, 7.5),
        ("gemini/gemini-4-argon", "gemini", 4.0, 20.0),
        ("gemini/gemini-omni-1.2-flash", "gemini", 1.5, 9.0),
        ("gemini/gemini-nano-banana-3", "gemini", 1.5, 7.5),
        ("gemini/gemini-3.6-flash", "gemini", 0.75, 3.75),
        ("vertex_ai/gemini-4-carbon", "vertex_ai", 4.0, 20.0),
        ("vertex_ai/gemini-4-neon", "vertex_ai", 3.0, 15.0),
        ("vertex_ai/gemini-4-hydrogen", "vertex_ai", 1.5, 7.5),
        ("vertex_ai/gemini-4-argon", "vertex_ai", 4.0, 20.0),
        ("vertex_ai/gemini-3.6-flash", "vertex_ai", 0.75, 3.75),
        # xAI Grok 4.5-4.7
        ("xai/grok-4.7", "xai", 2.0, 6.0),
        ("xai/grok-4.6", "xai", 2.0, 6.0),
        ("xai/grok-4.5", "xai", 2.0, 6.0),
        # DeepSeek V4
        ("deepseek/deepseek-v4.1-flash", "deepseek", 0.12, 0.48),
        ("deepseek/deepseek-v4.1-flash-1017", "deepseek", 0.3, 1.2),
        ("deepseek/deepseek-v4-pro-0813", "deepseek", 1.32, 3.96),
        ("deepseek/deepseek-v4-flash-0731", "deepseek", 0.06, 0.18),
        # Mistral Large 4 & Pixtral
        ("mistral/mistral-large-4-0", "mistral", 0.7, 2.1),
        ("mistral/pixtral-large-2502", "mistral", 2.0, 6.0),
        # OpenRouter flagships (Qwen, Kimi, Meta Muse, Claude 5.5, GPT-6.2, Gemini 4)
        ("openrouter/anthropic/claude-opus-5.5", "openrouter", 4.0, 20.0),
        ("openrouter/openai/gpt-6.2-astra", "openrouter", 8.0, 40.0),
        ("openrouter/google/gemini-4-carbon", "openrouter", 4.0, 20.0),
        ("openrouter/qwen/qwen4-max", "openrouter", 1.425, 4.275),
        ("openrouter/qwen/qwen4-35b-a3b", "openrouter", 0.06, 0.36),
        ("openrouter/qwen/qwen3.8-max-prime", "openrouter", 4.0, 12.0),
        ("openrouter/moonshotai/kimi-k3.1-pro", "openrouter", 0.253, 8.1),
        ("openrouter/moonshotai/kimi-k3", "openrouter", 3.0, 15.0),
        ("openrouter/meta/muse-wonder", "openrouter", 4.0, 20.0),
        ("openrouter/meta/muse-spark-open", "openrouter", 1.25, 4.25),
        ("openrouter/meta/muse-ember", "openrouter", 0.1, 0.5),
    ],
)
def test_flagship_models_present_in_catalog_with_accurate_pricing(
    model_id, expected_provider, expected_in, expected_out
):
    assert is_model_in_catalog(model_id) is True
    assert get_provider_for_model(model_id) == expected_provider
    pricing = get_model_pricing(model_id)
    assert pricing is not None
    assert pricing["input_per_1M_tokens"] == pytest.approx(expected_in)
    assert pricing["output_per_1M_tokens"] == pytest.approx(expected_out)


@pytest.mark.parametrize(
    ("upstream_id", "expected_in", "expected_out"),
    [
        # Previously WRONG_FUZZY_MATCH rows in models-census.csv
        ("x-ai/grok-4.7", 2.0, 6.0),
        ("x-ai/grok-4.6", 2.0, 6.0),
        ("x-ai/grok-4.5", 2.0, 6.0),
        ("mistralai/mistral-large-4-0", 0.7, 2.1),
        ("anthropic/claude-opus-5.5", 4.0, 20.0),
        # Vendor-prefixed OpenRouter IDs must resolve cleanly without fuzzy mismatches
        ("google/gemini-4-carbon", 4.0, 20.0),
        ("qwen/qwen4-max", 1.425, 4.275),
        ("moonshotai/kimi-k3", 3.0, 15.0),
        ("moonshotai/kimi-k3.1-pro", 0.253, 8.1),
        ("meta/muse-spark-1.3-contributor", 0.1, 0.2),
        ("meta-llama/llama-4-maverick", 0.35, 1.0),
    ],
)
def test_upstream_vendor_ids_resolve_without_wrong_fuzzy_match(
    upstream_id, expected_in, expected_out
):
    info = get_model_info(upstream_id)
    assert info is not None
    cost = calculate_total_cost(
        upstream_id, {"prompt_tokens": 1_000_000, "completion_tokens": 1_000_000}
    )
    assert cost["pricing_source"] == "available_models"
    assert cost["prompt_cost"] == pytest.approx(expected_in)
    assert cost["completion_cost"] == pytest.approx(expected_out)


def test_available_models_has_no_duplicate_model_names():
    names = [m["model_name"] for m in AVAILABLE_MODELS]
    assert len(names) == len(set(names))


# ---------------------------------------------------------------------------
# 2. Retired & dead OpenRouter pruning + historical pricing preservation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "dead_id",
    [
        "o4-mini",
        "o3-mini",
        "o1",
        "o1-2024-12-17",
        "deepseek-coder",
        "perplexity/llama-3.1-70b-instruct",
        "perplexity/llama-3.1-8b-instruct",
        "vertex_ai/gemini-1.5-pro-002",
        "vertex_ai/gemini-1.5-flash-002",
        "gemini-1.5-pro",
        "openrouter/openai/o4-mini",
        "openrouter/anthropic/claude-opus-4",
        "openrouter/anthropic/claude-sonnet-4",
        "openrouter/anthropic/claude-3.7-sonnet",
        "openrouter/google/gemini-2.5-pro",
        "openrouter/google/gemini-2.5-flash",
        "openrouter/google/gemini-2.0-flash-001",
        "openrouter/deepseek/deepseek-r1",
        "openrouter/x-ai/grok-4",
        "openrouter/x-ai/grok-3",
        "openrouter/x-ai/grok-3-mini",
        "openrouter/mistralai/mistral-large-2411",
        "openrouter/mistralai/mistral-medium-3",
        "openrouter/qwen/qwen3-235b-a22b",
    ],
)
def test_retired_and_dead_openrouter_models_absent_from_pickers(dead_id):
    assert dead_id in RETIRED_MODEL_IDS
    assert not any(m["model_name"] == dead_id for m in AVAILABLE_MODELS)
    mgr = LiteLLMModelManager(model_name="")
    assert not any(m["model_name"] == dead_id for m in mgr.models)
    assert is_model_in_catalog(dead_id) is False


@pytest.mark.parametrize(
    ("retired_id", "expected_in", "expected_out"),
    [
        ("o4-mini", 1.1, 4.4),
        ("o3-mini", 1.1, 4.4),
        ("o1", 15.0, 60.0),
        ("o1-2024-12-17", 15.0, 60.0),
        ("deepseek-coder", 1.0, 1.0),
        ("vertex_ai/gemini-1.5-pro-002", 3.5, 10.5),
    ],
)
def test_retired_models_preserve_historical_pricing_for_saved_logs(
    retired_id, expected_in, expected_out
):
    pricing = get_model_pricing(retired_id)
    assert pricing is not None
    assert pricing["input_per_1M_tokens"] == pytest.approx(expected_in)
    assert pricing["output_per_1M_tokens"] == pytest.approx(expected_out)


# ---------------------------------------------------------------------------
# 3. Org-aware gateway discovery across direct providers + usable route filter
# ---------------------------------------------------------------------------


def test_org_aware_gateway_discovery_covers_direct_providers_and_filters_unusable_routes():
    fake_creds = [
        SimpleNamespace(
            id="c-openai",
            provider_name="openai",
            models_list=[
                "gpt-6.3-preview",
                "openai/gpt-6.3-mini",
                "o4-mini",  # retired -> filtered
                "text-embedding-3-large",  # non-chat embedding -> filtered
                "gpt-6.2-astra:batch",  # batch-only -> filtered
            ],
        ),
        SimpleNamespace(
            id="c-anthropic",
            provider_name="anthropic",
            models_list=["claude-opus-5-6", "anthropic/claude-fable-5-3"],
        ),
        SimpleNamespace(
            id="c-google",
            provider_name="google",
            models_list=["gemini-4.5-pro", "models/gemini-4.5-flash"],
        ),
        SimpleNamespace(
            id="c-vertex",
            provider_name="vertex_ai",
            models_list=[
                "gemini-4.5-pro",
                "claude-3-7-sonnet@20250219",  # requires vertexai SDK -> filtered when SDK absent
            ],
        ),
        SimpleNamespace(
            id="c-xai",
            provider_name="xai",
            models_list=["grok-4.8", "x-ai/grok-4.8-mini"],
        ),
        SimpleNamespace(
            id="c-deepseek",
            provider_name="deepseek",
            models_list=["deepseek-v4.2-pro"],
        ),
        SimpleNamespace(
            id="c-mistral",
            provider_name="mistral",
            models_list=["mistral-large-4-5"],
        ),
        SimpleNamespace(
            id="c-openrouter",
            provider_name="openrouter",
            models_list=[
                "vendor/new-or-model",
                "openai/o4-mini",  # retired -> filtered
                "openai/gpt-6.2-astra:batch",  # batch -> filtered
                "invalid model id with spaces",
            ],
        ),
    ]

    with (
        patch.object(
            gateway_provider_keys,
            "_active_gateway_credentials",
            return_value=fake_creds,
        ),
        patch.object(catalog_mod, "vertex_ai_sdk_available", return_value=False),
    ):
        discovered = gateway_provider_keys.get_gateway_discovered_models("org-1")
        by_name = {m["model_name"]: m for m in discovered}

        # Direct providers discovered with normalized LiteLLM IDs
        assert by_name["gpt-6.3-preview"]["providers"] == "openai"
        assert by_name["gpt-6.3-mini"]["providers"] == "openai"
        assert by_name["claude-opus-5-6"]["providers"] == "anthropic"
        assert by_name["claude-fable-5-3"]["providers"] == "anthropic"
        assert by_name["gemini/gemini-4.5-pro"]["providers"] == "gemini"
        assert by_name["gemini/gemini-4.5-flash"]["providers"] == "gemini"
        assert by_name["vertex_ai/gemini-4.5-pro"]["providers"] == "vertex_ai"
        assert by_name["xai/grok-4.8"]["providers"] == "xai"
        assert by_name["xai/grok-4.8-mini"]["providers"] == "xai"
        assert by_name["deepseek/deepseek-v4.2-pro"]["providers"] == "deepseek"
        assert by_name["mistral/mistral-large-4-5"]["providers"] == "mistral"
        assert by_name["openrouter/vendor/new-or-model"]["providers"] == "openrouter"

        # Unusable / retired / SDK-blocked routes excluded
        assert "o4-mini" not in by_name
        assert "openrouter/openai/o4-mini" not in by_name
        assert "text-embedding-3-large" not in by_name
        assert "gpt-6.2-astra:batch" not in by_name
        assert "openrouter/openai/gpt-6.2-astra:batch" not in by_name
        assert "vertex_ai/claude-3-7-sonnet@20250219" not in by_name

        # exclude_providers respects both strings and lists
        no_openai = gateway_provider_keys.get_gateway_discovered_models(
            "org-1", exclude_providers="openai"
        )
        assert not any(m["providers"] == "openai" for m in no_openai)
        assert any(m["providers"] == "anthropic" for m in no_openai)

        # Compatibility wrapper returns only OpenRouter entries
        or_only = gateway_provider_keys.get_gateway_openrouter_models("org-1")
        assert [m["model_name"] for m in or_only] == ["openrouter/vendor/new-or-model"]


def test_prompt_experiment_and_eval_pickers_agree_on_flagships_discovered_and_retired():
    """All backend model picker entrypoints resolve through the same org-aware
    LiteLLMModelManager registry and agree on available, discovered, and retired IDs.
    """
    fake_creds = [
        SimpleNamespace(
            id="c-openai",
            provider_name="openai",
            models_list=["gpt-6.3-org-beta", "o4-mini"],
        ),
        SimpleNamespace(
            id="c-anthropic",
            provider_name="anthropic",
            models_list=["claude-opus-5-6-org-beta"],
        ),
    ]
    empty_custom_qs = Mock()
    empty_custom_qs.values.return_value = []

    with (
        patch.object(
            gateway_provider_keys,
            "_active_gateway_credentials",
            return_value=fake_creds,
        ),
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_models.CustomAIModel.objects.filter",
            return_value=empty_custom_qs,
        ),
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_models.CustomAIModel.objects.get",
            side_effect=ModelNotInCatalog("unused"),
        ),
    ):
        # Prompt Playground / Run Prompt / Experiments (models_list & options view)
        prompt_mgr = LiteLLMModelManager(model_name="", organization_id="org-1")
        # Evals (evals.py & eval_runner.py pass exclude_providers="custom")
        eval_mgr = LiteLLMModelManager(
            model_name="", organization_id="org-1", exclude_providers="custom"
        )

        prompt_names = {m["model_name"] for m in prompt_mgr.models}
        eval_names = {m["model_name"] for m in eval_mgr.models}

        # Newly available native flagships + org-discovered direct models agree
        for expected in (
            "gpt-6.2-astra",
            "claude-opus-5-5",
            "gemini/gemini-4-carbon",
            "gpt-6.3-org-beta",
            "claude-opus-5-6-org-beta",
        ):
            assert expected in prompt_names
            assert expected in eval_names
            assert is_model_in_catalog(expected, organization_id="org-1") is True

        # Confirmed retired models hidden identically everywhere
        for retired in ("o4-mini", "openrouter/openai/o4-mini"):
            assert retired not in prompt_names
            assert retired not in eval_names
            assert is_model_in_catalog(retired, organization_id="org-1") is False

        assert get_provider_for_model("gpt-6.3-org-beta", organization_id="org-1") == "openai"
        assert (
            get_provider_for_model("claude-opus-5-6-org-beta", organization_id="org-1")
            == "anthropic"
        )


# ---------------------------------------------------------------------------
# 4. C0869: Custom-model credential validation & credential_provider propagation
# ---------------------------------------------------------------------------


def test_c0869_custom_model_lookup_validates_credentials_and_sets_provider():
    """Removing the dead else-block in stored_credential_lookup activates
    custom_model_credential_error for invalid custom credentials while
    preserving valid lookups and setting manager.credential_provider.
    """
    invalid_anthropic = SimpleNamespace(
        provider="anthropic",
        actual_json={"api_key": "   "},
    )
    mgr = LiteLLMModelManager.__new__(LiteLLMModelManager)
    mgr.model_name = "my-custom-claude"
    mgr.organization_id = "org-1"
    mgr.models = []
    mgr.exclude_providers = []
    mgr.credential_provider = None

    with patch(
        "agentic_eval.core_evals.run_prompt.litellm_models.CustomAIModel.objects.get",
        return_value=invalid_anthropic,
    ):
        with pytest.raises(InvalidCustomModelKeyError) as exc_info:
            mgr.get_api_key("org-1")
    assert exc_info.value.provider == "anthropic"

    valid_anthropic = SimpleNamespace(
        provider="anthropic",
        actual_json={"api_key": "sk-ant-valid-test-value"},
    )
    with patch(
        "agentic_eval.core_evals.run_prompt.litellm_models.CustomAIModel.objects.get",
        return_value=valid_anthropic,
    ):
        creds = mgr.get_api_key("org-1")
    assert creds == {"api_key": "sk-ant-valid-test-value"}
    assert mgr.credential_provider == "anthropic"

    # Optimizer credential mapping still rejects mismatched providers & missing provider
    from model_hub.utils.custom_model_credentials import CustomModelCredentialError

    with pytest.raises(CustomModelCredentialError):
        litellm_credential_kwargs("openai/gpt-6.2-astra", "sk-ant-val", "anthropic")

    with pytest.raises(CustomModelCredentialError):
        litellm_credential_kwargs("gpt-6.2-astra", "sk-openai-val", None)
