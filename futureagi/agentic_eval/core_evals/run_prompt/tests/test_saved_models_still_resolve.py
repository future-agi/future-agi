"""A model that a release offered goes on resolving, whatever became of it.

``models_resolved_by_v1_68_2.json`` is every name that the model list of v1.68.2
resolved, with its provider and mode, read from that release's own files. A saved
prompt, experiment or evaluation may name any of them.
"""

import json
from pathlib import Path

import pytest

from agentic_eval.core_evals.run_prompt import available_models as catalog
from agentic_eval.core_evals.run_prompt.litellm_models import LiteLLMModelManager
from agentic_eval.core_evals.run_prompt.model_pricing import (
    get_model_info,
    list_available_models,
)
from model_hub.utils.llm_providers import is_model_in_catalog
from model_hub.utils.utils import get_model_mode

RELEASED = json.loads(
    (Path(__file__).parent / "models_resolved_by_v1_68_2.json").read_text()
)
RETIRED = {row["model_name"]: row for row in catalog.RETIRED_MODELS}


@pytest.fixture(scope="module")
def manager():
    return LiteLLMModelManager(model_name="")


def test_every_name_of_the_release_resolves(manager):
    lost, moved = [], {}
    for name, (provider, mode) in RELEASED.items():
        if not catalog.vertex_ai_sdk_available() and catalog.vertex_model_requires_sdk(
            name, provider, mode
        ):
            continue  # that release's image did not offer it either
        found = manager.resolve_model_alias(name)
        if found is None or not is_model_in_catalog(name):
            lost.append(name)
        elif found != (provider, name) or get_model_mode(name) != mode:
            moved[name] = (found, get_model_mode(name))
    assert lost == []
    # An id whose row is gone resolves by its prefix, and is a chat model there.
    assert moved == {}


def test_a_retired_model_is_found_when_saved_and_offered_to_nobody(manager):
    assert len(RETIRED) >= 18
    offered = {row["model_name"] for row in manager.models}
    listed = {row["model_name"] for row in catalog.AVAILABLE_MODELS}
    for name, row in RETIRED.items():
        assert name not in offered | listed | set(list_available_models())
        assert manager.find_hidden_model(name) is row
        assert get_model_info(name) is row
        assert get_model_mode(name) == row["mode"]


def test_no_other_name_finds_a_retired_model():
    for name in RELEASED.keys() - RETIRED.keys():
        info = get_model_info(name)
        assert info is None or info["model_name"] not in RETIRED


def test_an_exclusion_of_the_provider_holds_for_a_retired_model():
    manager = LiteLLMModelManager(model_name="", exclude_providers=["groq"])
    assert manager.resolve_model_alias("groq/llama3-8b-8192") is None


def test_a_customers_own_listing_offers_a_retired_model(monkeypatch):
    """A deployment of the customer's own at the provider, which its listing has."""
    from model_hub.services import gateway_provider_keys

    name = "fireworks_ai/accounts/fireworks/models/qwen2-72b-instruct"
    listed = {
        "model_name": name,
        "providers": "fireworks_ai",
        "api_key_name": "FIREWORKS_AI_API_KEY",
        "mode": "chat",
    }
    monkeypatch.setattr(
        gateway_provider_keys,
        "get_discovered_models_snapshot",
        lambda *_args, **_kwargs: ([listed], {"fireworks_ai"}),
    )
    monkeypatch.setattr(LiteLLMModelManager, "_add_custom_models", lambda *a, **k: None)
    manager = LiteLLMModelManager(model_name="", organization_id="an-organization")
    assert name in {row["model_name"] for row in manager.models}
    assert manager.resolve_model_alias(name) == ("fireworks_ai", name)
    assert name.lower() not in gateway_retired_ids()


def gateway_retired_ids():
    from agentic_eval.core_evals.run_prompt.litellm_models import RETIRED_MODEL_IDS

    return {model_id.lower() for model_id in RETIRED_MODEL_IDS}


def _stub_catalog_only_manager(monkeypatch):
    from model_hub.services import gateway_provider_keys

    monkeypatch.setattr(
        gateway_provider_keys,
        "get_discovered_models_snapshot",
        lambda *_args, **_kwargs: ([], set()),
    )
    monkeypatch.setattr(LiteLLMModelManager, "_add_custom_models", lambda *a, **k: None)


@pytest.mark.parametrize("model_name", ["groq/playai-tts", "groq/playai-tts-arabic"])
def test_retired_tts_model_returns_voices(monkeypatch, model_name):
    from types import SimpleNamespace

    from model_hub.views import run_prompt as run_prompt_views

    _stub_catalog_only_manager(monkeypatch)
    monkeypatch.setattr(run_prompt_views, "get_custom_voices", lambda **_kwargs: [])

    request = SimpleNamespace(
        organization=SimpleNamespace(id="org-1"),
        workspace=None,
        query_params={"model": model_name},
        user=SimpleNamespace(is_authenticated=True),
    )
    response = run_prompt_views.LiteLLMModelVoicesView().get(request)

    assert response.status_code == 200
    result = response.data["result"]
    row = RETIRED[model_name]
    assert result["model_name"] == model_name
    assert result["provider"] == row["providers"]
    assert [v["id"] for v in result["supported_voices"]] == row["supported_voices"]
    assert result["supported_formats"] == row.get("supported_formats", [])
    assert result["default_voice"] == row["supported_voices"][0]


def test_unknown_tts_model_still_returns_404(monkeypatch):
    from types import SimpleNamespace

    from model_hub.views import run_prompt as run_prompt_views

    _stub_catalog_only_manager(monkeypatch)
    request = SimpleNamespace(
        organization=SimpleNamespace(id="org-1"),
        workspace=None,
        query_params={"model": "groq/does-not-exist"},
        user=SimpleNamespace(is_authenticated=True),
    )
    response = run_prompt_views.LiteLLMModelVoicesView().get(request)
    assert response.status_code == 404


_RETIRED_EXPERIMENT_CASES = [
    ("groq/llama3-8b-8192", "groq"),
    ("groq/playai-tts", "groq"),
    ("fireworks_ai/accounts/fireworks/models/qwen2-72b-instruct", "fireworks_ai"),
    (
        "fireworks_ai/accounts/fireworks/models/llama-v3p2-11b-vision-instruct",
        "fireworks_ai",
    ),
]


@pytest.mark.parametrize("model_name,expected_provider", _RETIRED_EXPERIMENT_CASES)
def test_experiment_prompt_config_serializer_resolves_retired_model(
    monkeypatch, model_name, expected_provider
):
    from model_hub.models.choices import ProviderLogoUrls
    from model_hub.models.experiments import ExperimentPromptConfig
    from model_hub.serializers.experiments import (
        ExperimentPromptConfigOutputSerializer,
    )

    _stub_catalog_only_manager(monkeypatch)
    instance = ExperimentPromptConfig(
        name="saved-config",
        model=model_name,
        model_params={"temperature": 0.5},
    )
    data = ExperimentPromptConfigOutputSerializer(
        instance, context={"organization_id": "org-1"}
    ).data

    assert data.get("providers") == expected_provider
    assert data.get("logo_url") == ProviderLogoUrls.get_url_by_provider(
        expected_provider
    )


@pytest.mark.parametrize("model_name,expected_provider", _RETIRED_EXPERIMENT_CASES)
def test_experiments_table_serializer_augments_retired_model(
    monkeypatch, model_name, expected_provider
):
    from types import SimpleNamespace

    from model_hub.models.choices import ProviderLogoUrls
    from model_hub.serializers import experiments as experiments_serializers

    _stub_catalog_only_manager(monkeypatch)
    monkeypatch.setattr(
        experiments_serializers, "get_current_organization", lambda: None
    )
    instance = SimpleNamespace(
        name="saved-experiment",
        dataset=SimpleNamespace(pk="dataset-1"),
        column=None,
        user_eval_template_ids=[],
        prompt_config=[
            {
                "model_params": {
                    model_name: {"temperature": 0.5},
                }
            }
        ],
        user=SimpleNamespace(organization=SimpleNamespace(id="org-1")),
    )
    data = experiments_serializers.ExperimentsTableSerializer(instance).data
    model_params = data["prompt_config"][0]["model_params"]

    assert model_params[model_name].get("providers") == expected_provider
    assert model_params[model_name].get(
        "logo_url"
    ) == ProviderLogoUrls.get_url_by_provider(expected_provider)


def test_prompt_config_known_model_matches_retired_by_exact_name_only():
    from model_hub.serializers.run_prompt import PromptConfigSerializer

    assert PromptConfigSerializer._is_known_model("groq/gemma2-9b-it") is True
    assert PromptConfigSerializer._is_known_model("vllm-own/gemma2-9b-it") is False
    assert PromptConfigSerializer._is_known_model("gemma2-9b-it") is False


def test_experiments_table_serializer_skips_unknown_before_retired(monkeypatch):
    from types import SimpleNamespace

    from model_hub.models.choices import ProviderLogoUrls
    from model_hub.serializers import experiments as experiments_serializers

    _stub_catalog_only_manager(monkeypatch)
    monkeypatch.setattr(
        experiments_serializers, "get_current_organization", lambda: None
    )
    model_name = "groq/llama3-8b-8192"
    instance = SimpleNamespace(
        name="saved-experiment",
        dataset=SimpleNamespace(pk="dataset-1"),
        column=None,
        user_eval_template_ids=[],
        prompt_config={
            "model_params": {
                "unknown/nonexistent-model": {"temperature": 0.2},
                model_name: {"temperature": 0.5},
            }
        },
        user=SimpleNamespace(organization=SimpleNamespace(id="org-1")),
    )
    data = experiments_serializers.ExperimentsTableSerializer(instance).data
    model_params = data["prompt_config"]["model_params"]

    assert "providers" not in model_params["unknown/nonexistent-model"]
    assert model_params[model_name].get("providers") == "groq"
    assert model_params[model_name].get(
        "logo_url"
    ) == ProviderLogoUrls.get_url_by_provider("groq")
