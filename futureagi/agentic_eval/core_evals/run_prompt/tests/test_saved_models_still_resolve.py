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
