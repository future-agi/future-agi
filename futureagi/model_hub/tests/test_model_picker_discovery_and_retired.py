"""Tests for model picker live discovery, authoritative pruning, native Model Hub key sync, and retired IDs."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from agentcc.models.provider_credential import AgentccProviderCredential
from agentcc.views.provider_credential import AgentccProviderCredentialViewSet
from agentic_eval.core_evals.run_prompt.available_models import (
    AVAILABLE_MODELS,
    LEGACY_RETIRED_MODELS,
)
from agentic_eval.core_evals.run_prompt.litellm_models import (
    RETIRED_MODEL_IDS,
    LiteLLMModelManager,
)
from integrations.services.credentials import CredentialManager
from model_hub.models.api_key import ApiKey
from model_hub.services.gateway_provider_keys import (
    discover_and_persist_native_key_models,
    get_discovered_models_snapshot,
)
from model_hub.views.run_prompt import LiteLLMModelListView


def test_retired_openrouter_o3_absent_from_active_catalog_and_flagships_present():
    names = {m["model_name"] for m in AVAILABLE_MODELS if isinstance(m, dict)}
    assert "openrouter/openai/o3" not in names
    assert "openrouter/openai/o3" in RETIRED_MODEL_IDS
    assert "gpt-6.2-sol" in names
    assert "gpt-6.3-astra" in names
    assert "gemini/gemini-4-neon" in names
    assert "claude-opus-5-5" in names
    assert "openrouter/openai/o3" in LEGACY_RETIRED_MODELS


@pytest.mark.django_db
def test_openrouter_three_models_excludes_o3_and_twelve_hand_entered_keeps_bundled(
    organization,
):
    enc = CredentialManager.encrypt({"api_key": "sk-or-test-key"})
    cred = AgentccProviderCredential.objects.create(
        organization=organization,
        provider_name="openrouter",
        api_format="openai",
        base_url="https://openrouter.ai/api",
        encrypted_credentials=enc,
        models_list=[
            "google/gemini-3.5-flash-lite",
            "openai/o3",
            "anthropic/claude-opus-5-5",
        ],
        is_active=True,
    )

    mgr = LiteLLMModelManager(
        model_name="", organization_id=organization.id, workspace_id=cred.workspace_id
    )
    model_names = {m["model_name"] for m in mgr.models}
    assert "openrouter/google/gemini-3.5-flash-lite" in model_names
    assert "openrouter/openai/o3" not in model_names

    # Even with >= 10 hand-entered model IDs (without live authoritative sync),
    # bundled OpenAI flagships must NOT be dropped.
    cred.provider_name = "openai"
    cred.models_list = [f"custom-entered-model-{i}" for i in range(12)]
    cred.extra_config = {}
    cred.save()

    mgr2 = LiteLLMModelManager(
        model_name="", organization_id=organization.id, workspace_id=cred.workspace_id
    )
    model_names_2 = {m["model_name"] for m in mgr2.models}
    assert "gpt-4o-mini" in model_names_2
    assert "gpt-6.2-sol" in model_names_2
    assert "custom-entered-model-0" in model_names_2


@pytest.mark.django_db
def test_provider_fetch_models_sets_authoritative_flag_and_prunes_unserved_bundled(
    organization,
    user,
):
    enc = CredentialManager.encrypt({"api_key": "sk-openai-live-sync"})
    cred = AgentccProviderCredential.objects.create(
        organization=organization,
        provider_name="openai",
        api_format="openai",
        base_url="https://api.openai.com",
        encrypted_credentials=enc,
        models_list=[],
        extra_config={},
        is_active=True,
    )

    req = APIRequestFactory().post(
        "/agentcc/provider-credentials/fetch_models/",
        data={"provider_name": "openai"},
        format="json",
    )
    force_authenticate(req, user=user)
    req.organization = organization

    view = AgentccProviderCredentialViewSet.as_view({"post": "fetch_models"})
    with (
        patch.object(
            AgentccProviderCredentialViewSet,
            "get_queryset",
            return_value=AgentccProviderCredential.objects.filter(pk=cred.pk),
        ),
        patch.object(
            AgentccProviderCredentialViewSet,
            "_fetch_models_from_provider",
            return_value=[{"id": "gpt-6.2-sol"}, {"id": "gpt-6.3-astra"}],
        ),
    ):
        resp = view(req)

    assert resp.status_code == 200, resp.data
    cred.refresh_from_db()
    assert cred.extra_config.get("models_catalog_authoritative") is True
    assert "gpt-6.2-sol" in cred.models_list

    discovered, authoritative = get_discovered_models_snapshot(
        organization.id, workspace_id=cred.workspace_id
    )
    assert "openai" in authoritative
    mgr = LiteLLMModelManager(
        model_name="", organization_id=organization.id, workspace_id=cred.workspace_id
    )
    openai_names = {
        m["model_name"]
        for m in mgr.models
        if str(m.get("providers") or "").lower() == "openai"
    }
    assert "gpt-6.2-sol" in openai_names
    assert "gpt-6.3-astra" in openai_names
    assert "gpt-4o-mini" not in openai_names


@pytest.mark.django_db
def test_native_model_hub_api_key_discovers_and_persists_models_without_breaking_key(
    organization,
    user,
):
    api_key = ApiKey.objects.create(
        organization=organization,
        provider="openai",
        key="sk-native-live-test-key-1234",
        user=user,
    )

    discovered_ids = discover_and_persist_native_key_models(
        api_key,
        fetcher=lambda *_args: [
            {"id": "gpt-6.3-astra"},
            {"id": "gpt-6.2-sol"},
            {"id": "gpt-6-live-discovered-custom"},
        ],
    )
    assert "gpt-6-live-discovered-custom" in discovered_ids

    reloaded = ApiKey.objects.get(pk=api_key.pk)
    assert reloaded.actual_key == "sk-native-live-test-key-1234"
    assert reloaded.actual_json.get("models_catalog_authoritative") is True
    assert "gpt-6-live-discovered-custom" in reloaded.actual_json.get("models_list", [])

    mgr = LiteLLMModelManager(
        model_name="",
        organization_id=organization.id,
        workspace_id=reloaded.workspace_id,
    )
    names = {m["model_name"] for m in mgr.models}
    assert "gpt-6-live-discovered-custom" in names
    assert "gpt-4o-mini" not in names


@pytest.mark.django_db
def test_saved_prompt_referencing_retired_openrouter_o3_still_opens(organization, user):
    req = APIRequestFactory().get(
        "/model-hub/api/models_list/?name=openrouter/openai/o3"
    )
    force_authenticate(req, user=user)
    req.organization = organization
    resp = LiteLLMModelListView.as_view()(req)
    assert resp.status_code == 200, resp.data
    payload = (
        resp.data.get("result")
        if isinstance(resp.data, dict) and "result" in resp.data
        else resp.data
    )
    items = (
        payload.get("results", payload.get("models", payload))
        if isinstance(payload, dict)
        else payload
    )
    assert items and items[0] is not None, (
        f"unexpected models_list payload: {resp.data}"
    )
    assert items[0]["model_name"] == "openrouter/openai/o3"
