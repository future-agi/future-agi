"""OME-1626 regression tests: authoritative discovery superseding stale bundled IDs,
Model Hub-only native key discovery, and agreement across Prompts, Experiments, and Evals pickers.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agentic_eval.core_evals.run_prompt.litellm_models import (
    RETIRED_MODEL_IDS,
    LiteLLMModelManager,
)
from model_hub.services import gateway_provider_keys


def test_authoritative_discovery_supersedes_stale_bundled_entries_dynamically():
    """When a provider supplies an authoritative live model snapshot, bundled
    entries for that provider that upstream dropped disappear dynamically even
    without appearing in the static RETIRED_MODEL_IDS set.
    """
    authoritative_openai = SimpleNamespace(
        id="c-openai-live",
        provider_name="openai",
        models_catalog_authoritative=True,
        models_list=["gpt-6.2-sol", "gpt-6.3-live-only"],
    )
    empty_custom_qs = Mock()
    empty_custom_qs.values.return_value = []

    with (
        patch.object(
            gateway_provider_keys,
            "_active_gateway_credentials",
            return_value=[authoritative_openai],
        ),
        patch.object(
            gateway_provider_keys,
            "_active_model_hub_native_keys",
            return_value=[],
        ),
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_models.CustomAIModel.objects.filter",
            return_value=empty_custom_qs,
        ),
    ):
        prompt_mgr = LiteLLMModelManager(model_name="", organization_id="org-auth")
        experiment_mgr = LiteLLMModelManager(model_name="", organization_id="org-auth")
        eval_mgr = LiteLLMModelManager(
            model_name="", organization_id="org-auth", exclude_providers="custom"
        )

    for mgr in (prompt_mgr, experiment_mgr, eval_mgr):
        openai_ids = {
            m["model_name"] for m in mgr.models if m.get("providers") == "openai"
        }
        assert "gpt-6.2-sol" in openai_ids
        assert "gpt-6.3-live-only" in openai_ids
        # Bundled OpenAI IDs omitted by the authoritative discovery snapshot are superseded!
        assert "gpt-4o" not in openai_ids
        assert "gpt-4o" not in RETIRED_MODEL_IDS
        # Other providers remain untouched.
        all_ids = {m["model_name"] for m in mgr.models}
        assert "claude-opus-5-5" in all_ids
        assert "gemini/gemini-4-neon" in all_ids


def test_model_hub_only_native_keys_discover_models_without_gateway_credentials():
    """Workspaces with Model Hub-only native ApiKey rows (no AI Gateway
    credential) still surface discovered models across all three pickers.
    """
    native_openai = SimpleNamespace(
        id="k-native-1",
        provider="openai",
        config_json=json.dumps({"models_list": ["gpt-6.4-native-discovered"]}),
    )
    empty_custom_qs = Mock()
    empty_custom_qs.values.return_value = []

    with (
        patch.object(
            gateway_provider_keys,
            "_active_gateway_credentials",
            return_value=[],
        ),
        patch.object(
            gateway_provider_keys,
            "_active_model_hub_native_keys",
            return_value=[native_openai],
        ),
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_models.CustomAIModel.objects.filter",
            return_value=empty_custom_qs,
        ),
    ):
        prompt_mgr = LiteLLMModelManager(model_name="", organization_id="org-native")
        eval_mgr = LiteLLMModelManager(
            model_name="", organization_id="org-native", exclude_providers="custom"
        )

    assert any(
        m["model_name"] == "gpt-6.4-native-discovered" for m in prompt_mgr.models
    )
    assert any(m["model_name"] == "gpt-6.4-native-discovered" for m in eval_mgr.models)


def test_openrouter_claude_3_haiku_retired_and_absent_from_all_pickers():
    assert "openrouter/anthropic/claude-3-haiku" in RETIRED_MODEL_IDS
    empty_custom_qs = Mock()
    empty_custom_qs.values.return_value = []
    with (
        patch.object(
            gateway_provider_keys, "_active_gateway_credentials", return_value=[]
        ),
        patch.object(
            gateway_provider_keys, "_active_model_hub_native_keys", return_value=[]
        ),
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_models.CustomAIModel.objects.filter",
            return_value=empty_custom_qs,
        ),
    ):
        mgr = LiteLLMModelManager(model_name="", organization_id="org-ret")
    names = {m["model_name"] for m in mgr.models}
    assert "openrouter/anthropic/claude-3-haiku" not in names
    assert "openrouter/openai/o4-mini" not in names
    assert "o4-mini" not in names
