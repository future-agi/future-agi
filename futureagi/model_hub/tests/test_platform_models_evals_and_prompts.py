"""Real-DB regression tests for dynamic model discovery, gateway judge aliases,
prompt run failure status, and synthetic provider BYOK resolution."""

from __future__ import annotations

import uuid
from unittest.mock import MagicMock, patch

import pytest
from cryptography.fernet import Fernet
from django.core.cache import cache

from agentcc.models.provider_credential import AgentccProviderCredential
from agentic_eval.core_evals.run_prompt.available_models import AVAILABLE_MODELS
from agentic_eval.core_evals.run_prompt.litellm_models import LiteLLMModelManager
from ee.agenthub.synthetic_data_agent.provider_resolver import (
    SyntheticDataCredentialsError,
    resolve_synthetic_llm_config,
)
from evaluations.engine.instance import prepare_eval_config
from integrations.services.credentials import CredentialManager
from model_hub.models.api_key import ApiKey
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.utils.llm_providers import is_model_in_catalog
from model_hub.views.prompt_template import PromptTemplateViewSet

pytestmark = [pytest.mark.django_db]


@pytest.fixture(autouse=True)
def _test_encryption_key(settings):
    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode("ascii")
    settings.INTEGRATION_ENCRYPTION_KEY_EPHEMERAL = False
    CredentialManager._fernet_cache = None
    yield
    CredentialManager._fernet_cache = None


def _create_gateway_cred(
    organization,
    *,
    provider_name: str,
    api_key: str,
    models_list: list | None = None,
    workspace=None,
    extra_config: dict | None = None,
):
    encrypted = CredentialManager.encrypt({"api_key": api_key})
    return AgentccProviderCredential.objects.create(
        organization=organization,
        workspace=workspace,
        provider_name=provider_name,
        encrypted_credentials=encrypted,
        models_list=models_list if models_list is not None else [],
        extra_config=extra_config or {},
        is_active=True,
    )


def test_available_models_include_current_flagship_families():
    names = {m["model_name"] for m in AVAILABLE_MODELS if isinstance(m, dict)}
    assert any(n.startswith("gpt-6") for n in names)
    assert any("gemini-4" in n for n in names)
    assert "claude-opus-5-5" in names


def test_model_pickers_merge_discovered_models_prune_stale_and_honor_gateway_byok(
    auth_client, organization, workspace
):
    catalog_before = [m.copy() for m in AVAILABLE_MODELS if isinstance(m, dict)]
    headers = {
        "HTTP_X_ORGANIZATION_ID": str(organization.id),
        "HTTP_X_WORKSPACE_ID": str(workspace.id),
    }

    # Authoritative OpenAI gateway discovery (>= 5 chat models triggers authoritative pruning)
    live_openai_models = [
        "gpt-6.2-astra",
        "gpt-6.2-sol",
        "gpt-4o-mini",
        "gpt-4o",
        "gpt-6.9-live-discovered-test",
    ]
    _create_gateway_cred(
        organization,
        workspace=workspace,
        provider_name="openai",
        api_key="sk-live-openai-test-key-123456",
        models_list=live_openai_models,
        extra_config={"models_catalog_authoritative": True},
    )
    _create_gateway_cred(
        organization,
        workspace=workspace,
        provider_name="anthropic",
        api_key="sk-ant-live-test-key-123456",
        models_list=["claude-opus-5-5", "claude-live-discovered-test"],
    )

    options_resp = auth_client.get(
        "/model-hub/develops/retrieve_run_prompt_options/",
        **headers,
    )
    assert options_resp.status_code == 200, options_resp.content
    models = options_resp.json()["result"]["models"]
    by_name = {m["model_name"]: m for m in models}

    assert "gpt-6.9-live-discovered-test" in by_name
    assert by_name["gpt-6.9-live-discovered-test"]["is_available"] is True
    assert "claude-live-discovered-test" in by_name
    assert by_name["claude-live-discovered-test"]["is_available"] is True

    # Stale bundled OpenAI models that actually exist in AVAILABLE_MODELS must be pruned
    real_bundled_openai = next(
        m["model_name"]
        for m in AVAILABLE_MODELS
        if isinstance(m, dict)
        and str(m.get("providers") or "").strip().lower() == "openai"
        and m.get("model_name") not in live_openai_models
    )
    assert real_bundled_openai not in by_name
    pruned_list_resp = auth_client.get(
        f"/model-hub/api/models_list/?search={real_bundled_openai}",
        **headers,
    )
    assert pruned_list_resp.status_code == 200, pruned_list_resp.content
    assert all(
        r["model_name"] != real_bundled_openai
        for r in pruned_list_resp.json()["results"]
    )
    # Non-authoritative providers retain bundled models
    assert "claude-opus-5-5" in by_name
    assert by_name["claude-opus-5-5"]["is_available"] is True

    # LiteLLMModelListView also surfaces discovered models and marks gateway BYOK available
    list_resp = auth_client.get(
        "/model-hub/api/models_list/?search=gpt-6.9-live-discovered-test",
        **headers,
    )
    assert list_resp.status_code == 200, list_resp.content
    results = list_resp.json()["results"]
    assert any(
        r["model_name"] == "gpt-6.9-live-discovered-test" and r["is_available"] is True
        for r in results
    )

    # Single-model lookup accepts gateway-prefixed alias
    alias_resp = auth_client.get(
        "/model-hub/api/models_list/?name=openai/gpt-4o-mini",
        **headers,
    )
    assert alias_resp.status_code == 200, alias_resp.content
    assert any(r["model_name"] == "gpt-4o-mini" for r in alias_resp.json()["results"])

    # Global static catalog must remain unmutated
    assert [m for m in AVAILABLE_MODELS if isinstance(m, dict)] == catalog_before


def test_speech_models_keep_their_voices_after_an_openai_key_is_listed(
    auth_client, organization, workspace
):
    key = ApiKey.objects.create(
        organization=organization,
        workspace=workspace,
        provider="openai",
        key="synthetic-openai-key",
    )
    # OpenAI lists its speech models by their bare ids; tts-1-hd is not listed.
    key.record_discovered_models(["tts-1", "gpt-4o"])

    listed = auth_client.get("/model-hub/api/models_list/?search=tts-1")
    assert listed.status_code == 200, listed.content
    names = {r["model_name"] for r in listed.json()["results"]}
    assert "openai/tts-1" in names
    assert not names & {"tts-1", "tts-1-hd", "openai/tts-1-hd"}

    # A saved prompt may name the bare id, or a model the picker hides.
    for name in ("openai/tts-1", "tts-1", "openai/tts-1-hd"):
        response = auth_client.get(f"/model-hub/api/model_voices/?model={name}")
        assert response.status_code == 200, response.content
        result = response.json()["result"]
        assert len(result["supported_voices"]) == 6
        assert result["default_voice"] == "alloy"


def test_gateway_model_ids_resolve_for_eval_judges_with_direct_and_openrouter_byok(
    organization, workspace
):
    # Without any org keys, gateway-prefixed openai/gpt-4o-mini is still in catalog
    assert is_model_in_catalog("openai/gpt-4o-mini", organization_id=organization.id)
    assert is_model_in_catalog(
        "anthropic/claude-opus-5-5", organization_id=organization.id
    )
    assert is_model_in_catalog(
        "openrouter/openai/gpt-4o-mini", organization_id=organization.id
    )

    # Case 1: Only OpenRouter AI Gateway BYOK key is saved (common self-host setup)
    _create_gateway_cred(
        organization,
        workspace=workspace,
        provider_name="openrouter",
        api_key="sk-or-v1-test-gateway-byok-key-9999",
        models_list=["openai/gpt-4o-mini", "anthropic/claude-opus-5-5"],
    )

    eval_template = EvalTemplate.objects.create(
        name=f"gateway_judge_eval_{uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_id=991000 + int(uuid.uuid4().int % 80000),
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "rule_prompt": "Grade the answer on correctness.",
            "output": "Pass/Fail",
            "model": "openai/gpt-4o-mini",
        },
    )

    cfg, _ = prepare_eval_config(
        eval_template=eval_template,
        config={},
        model="openai/gpt-4o-mini",
        organization_id=organization.id,
        workspace_id=workspace.id,
    )
    assert cfg["provider"] == "openrouter"
    assert cfg["model"] == "openrouter/openai/gpt-4o-mini"
    assert cfg["api_key"] == "sk-or-v1-test-gateway-byok-key-9999"

    # Case 2: Direct OpenAI AI Gateway BYOK key takes precedence over OpenRouter fallback
    _create_gateway_cred(
        organization,
        workspace=workspace,
        provider_name="openai",
        api_key="sk-direct-openai-gw-key-8888",
        models_list=["gpt-4o-mini"],
    )

    manager = LiteLLMModelManager(
        "openai/gpt-4o-mini",
        organization_id=organization.id,
        workspace_id=workspace.id,
    )
    resolved_key = manager.get_api_key(
        organization_id=organization.id,
        workspace_id=workspace.id,
    )
    assert manager.credential_provider == "openai"
    assert resolved_key == "sk-direct-openai-gw-key-8888"


def test_prompt_run_boolean_is_run_and_failed_status_reporting(
    auth_client, organization, workspace, prompt_version
):
    template = prompt_version.original_template
    prompt_version.prompt_config_snapshot = {
        "messages": [{"role": "user", "content": "Hello {{name}}"}],
        "configuration": {"model": "gpt-4o-mini"},
    }
    prompt_version.variable_names = {"name": ["world"]}
    prompt_version.output = []
    prompt_version.save(
        update_fields=["prompt_config_snapshot", "variable_names", "output"]
    )

    headers = {
        "HTTP_X_ORGANIZATION_ID": str(organization.id),
        "HTTP_X_WORKSPACE_ID": str(workspace.id),
    }

    view = PromptTemplateViewSet()
    fake_ws = MagicMock()
    cache.clear()

    # 1. Provider failure with boolean is_run=True must execute run_prompt and report
    # status="failed" using safe backend-authored error copy (never raw internal str(e)).
    with (
        patch("model_hub.views.prompt_template.close_old_connections"),
        patch(
            "model_hub.views.prompt_template.RunPrompt.litellm_response",
            side_effect=RuntimeError(
                "internal secret traceback https://internal.svc/key=123"
            ),
        ) as mock_llm,
    ):
        view.run(
            template=template,
            execution=prompt_version,
            organization_id=str(organization.id),
            version_to_run=prompt_version.template_version,
            is_run=True,
            is_sdk=False,
            workspace=workspace,
            ws_manager=fake_ws,
        )

    mock_llm.assert_called_once()
    assert (
        fake_ws.notify_process_started.call_args.kwargs["process_type"] == "run_prompt"
    )

    status_resp = auth_client.get(
        f"/model-hub/prompt-templates/{template.id}/get-run-status/"
        f"?template_version={prompt_version.template_version}",
        **headers,
    )
    assert status_resp.status_code == 200, status_resp.content
    result = status_resp.json()["result"]
    assert result["status"] == "failed"
    assert "unexpected error" in (result["error_message"] or "").lower()
    assert "internal.svc" not in (result["error_message"] or "")
    assert "key=123" not in (result["error_message"] or "")

    # 2. Subsequent successful run with boolean is_run=True clears prior error and completes
    with (
        patch("model_hub.views.prompt_template.close_old_connections"),
        patch(
            "model_hub.views.prompt_template.RunPrompt.litellm_response",
            return_value=(
                "Hello world!",
                {"metadata": {"usage": {"total_tokens": 12}}},
            ),
        ),
    ):
        view.run(
            template=template,
            execution=prompt_version,
            organization_id=str(organization.id),
            version_to_run=prompt_version.template_version,
            is_run=True,
            is_sdk=False,
            workspace=workspace,
            ws_manager=fake_ws,
        )

    ok_resp = auth_client.get(
        f"/model-hub/prompt-templates/{template.id}/get-run-status/"
        f"?template_version={prompt_version.template_version}",
        **headers,
    )
    assert ok_resp.status_code == 200, ok_resp.content
    ok_result = ok_resp.json()["result"]
    assert ok_result["status"] == "completed"
    assert ok_result["error_message"] is None


def test_synthetic_provider_resolver_unmocked_db_byok_and_gateway_fallback(
    monkeypatch, organization, workspace
):
    for env_var in (
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_CLOUD_PROJECT",
        "OPENROUTER_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
    ):
        monkeypatch.delenv(env_var, raising=False)

    # No credentials anywhere -> clear actionable error
    with pytest.raises(SyntheticDataCredentialsError):
        resolve_synthetic_llm_config(
            model_name="vertex_ai/gemini-3.7-flash",
            provider="vertex_ai",
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
        )

    # AI Gateway BYOK OpenRouter credential resolves without Vertex credentials
    _create_gateway_cred(
        organization,
        workspace=workspace,
        provider_name="openrouter",
        api_key="sk-or-v1-synthetic-gateway-key-777",
    )
    gw_resolved = resolve_synthetic_llm_config(
        model_name="vertex_ai/gemini-3.7-flash",
        provider="vertex_ai",
        organization_id=str(organization.id),
        workspace_id=str(workspace.id),
    )
    assert gw_resolved.provider == "openrouter"
    assert gw_resolved.api_key == "sk-or-v1-synthetic-gateway-key-777"
    assert gw_resolved.source == "org_byok_fallback"

    # Native model_hub.ApiKey takes priority over gateway fallback for same provider
    ApiKey.objects.create(
        organization=organization,
        workspace=workspace,
        provider="openrouter",
        key="sk-or-v1-synthetic-native-key-888",
    )
    native_resolved = resolve_synthetic_llm_config(
        model_name="vertex_ai/gemini-3.7-flash",
        provider="vertex_ai",
        organization_id=str(organization.id),
        workspace_id=str(workspace.id),
    )
    assert native_resolved.provider == "openrouter"
    assert native_resolved.api_key == "sk-or-v1-synthetic-native-key-888"


def test_retired_openrouter_o3_is_hidden_and_non_authoritative_keys_keep_bundled_flagships(
    auth_client, organization, workspace
):
    headers = {
        "HTTP_X_ORGANIZATION_ID": str(organization.id),
        "HTTP_X_WORKSPACE_ID": str(workspace.id),
    }
    # Even with >=10 hand-entered IDs and no models_catalog_authoritative flag,
    # valid bundled OpenAI flagships must NOT be dropped.
    _create_gateway_cred(
        organization,
        workspace=workspace,
        provider_name="openai",
        api_key="sk-manual-openai-test-key-123456",
        models_list=[f"gpt-custom-manual-{i}" for i in range(12)],
        extra_config={},
    )
    # Retired openrouter/openai/o3 must never be offered even with <10 saved OpenRouter IDs.
    _create_gateway_cred(
        organization,
        workspace=workspace,
        provider_name="openrouter",
        api_key="sk-or-manual-test-key-123456",
        models_list=["google/gemini-3.5-flash-lite", "openai/o3"],
        extra_config={},
    )

    o3_resp = auth_client.get(
        "/model-hub/api/models_list/?search=openrouter/openai/o3",
        **headers,
    )
    assert o3_resp.status_code == 200, o3_resp.content
    assert all(
        r["model_name"] != "openrouter/openai/o3" for r in o3_resp.json()["results"]
    )

    flagship_resp = auth_client.get(
        "/model-hub/api/models_list/?search=gpt-4o-mini",
        **headers,
    )
    assert flagship_resp.status_code == 200, flagship_resp.content
    assert any(
        r["model_name"] == "gpt-4o-mini" for r in flagship_resp.json()["results"]
    )
