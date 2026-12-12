"""Workspace isolation for custom model credential and provider resolution.

Exercises real HTTP prompt preview, RunPrompt worker execution, evaluator
credential resolution, and LiteLLMModelManager lookups against PostgreSQL to
verify that:
- Workspace B never resolves Workspace A's custom model credentials or provider.
- A sibling workspace's custom model cannot shadow a catalog model or hijack
  handler routing when running without ambient workspace context.
- Org-level custom models (workspace=None) are inherited only by active,
  non-deleted workspaces of the same organization.
"""

from datetime import timedelta
from unittest.mock import MagicMock

import litellm
import pytest
import requests

from accounts.models import Organization, OrgApiKey
from accounts.models.workspace import Workspace
from agentic_eval.core_evals.run_prompt.litellm_models import (
    LiteLLMModelManager,
    MissingProviderKeyError,
    UnavailableModelError,
)
from agentic_eval.core_evals.run_prompt.litellm_response import RunPrompt
from evaluations.engine.instance import _get_credentials
from model_hub.models.api_key import ApiKey
from model_hub.models.custom_models import CustomAIModel
from model_hub.models.develop_dataset import Dataset, Row
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

pytestmark = pytest.mark.django_db

PREVIEW_URL = "/model-hub/develops/preview_run_prompt_column/"
COMPLETED = "Completed preview output"


def _completion(model="gpt-4o", text=COMPLETED):
    return litellm.ModelResponse(
        id="synthetic-custom-scope-completion",
        model=model,
        choices=[
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": text},
            }
        ],
        usage={"prompt_tokens": 4, "completion_tokens": 5, "total_tokens": 9},
    )


def _preview_payload(dataset, model):
    return {
        "dataset_id": str(dataset.id),
        "name": "Workspace scope preview",
        "first_n_rows": 1,
        "config": {
            "model": model,
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "Say hello"}]}
            ],
            "output_format": "string",
        },
    }


def _create_workspace(organization, creator, name, *, is_active=True, deleted=False):
    ws = Workspace.no_workspace_objects.create(
        name=name,
        organization=organization,
        is_default=False,
        is_active=is_active,
        created_by=creator,
    )
    if deleted:
        Workspace.no_workspace_objects.filter(pk=ws.pk).update(deleted=True)
        ws.deleted = True
    return ws


def _create_custom_model(
    organization, target_workspace, creator, user_model_id, provider, key_config
):
    row = CustomAIModel.no_workspace_objects.create(
        user_model_id=user_model_id,
        provider=provider,
        input_token_cost=0.01,
        output_token_cost=0.02,
        organization=organization,
        workspace=target_workspace,
        user=creator,
        key_config=dict(key_config),
    )
    if target_workspace is None:
        CustomAIModel.no_workspace_objects.filter(pk=row.pk).update(workspace=None)
        assert CustomAIModel.no_workspace_objects.filter(
            pk=row.pk, workspace__isnull=True
        ).exists()
    return row


def _create_dataset(organization, target_workspace, name):
    dataset = Dataset.no_workspace_objects.create(
        name=name, organization=organization, workspace=target_workspace
    )
    Row.no_workspace_objects.bulk_create([Row(dataset=dataset, order=0)])
    return dataset


def _make_run_prompt(model, organization_id, workspace_id):
    return RunPrompt(
        model=model,
        messages=[{"role": "user", "content": "Say hello"}],
        organization_id=organization_id,
        output_format="string",
        temperature=None,
        frequency_penalty=None,
        presence_penalty=None,
        max_tokens=None,
        top_p=None,
        response_format=None,
        tool_choice=None,
        tools=None,
        workspace_id=workspace_id,
    )


def test_preview_workspace_b_never_uses_workspace_a_custom_model(
    api_client, organization, user, workspace, monkeypatch
):
    provider = MagicMock(return_value=_completion())
    monkeypatch.setattr(litellm, "completion", provider)

    ws_a_key = "sk-synthetic-preview-ws-a"
    ws_b = _create_workspace(organization, user, "Preview WS B")
    _create_custom_model(
        organization,
        workspace,
        user,
        "ws-a-private-preview-model",
        "openai",
        {"api_key": ws_a_key},
    )
    ApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=ws_b,
        provider="openai",
        key="sk-synthetic-preview-ws-b-provider",
        user=user,
    )
    dataset_a = _create_dataset(organization, workspace, "WS A dataset")
    dataset_b = _create_dataset(organization, ws_b, "WS B dataset")

    # With no ambient workspace bound (org-level API key), workspace B's
    # dataset still must not resolve workspace A's custom model.
    org_api_key = OrgApiKey.no_workspace_objects.create(
        type="user", user=user, organization=organization, workspace=None
    )
    api_client.credentials(
        HTTP_X_API_KEY=org_api_key.api_key, HTTP_X_SECRET_KEY=org_api_key.secret_key
    )
    clear_workspace_context()
    resp_b_no_ambient = api_client.post(
        PREVIEW_URL,
        _preview_payload(dataset_b, "ws-a-private-preview-model"),
        format="json",
    )
    assert resp_b_no_ambient.status_code == 400, resp_b_no_ambient.json()
    assert "not available" in str(resp_b_no_ambient.json()).lower()
    provider.assert_not_called()

    key_b = OrgApiKey.no_workspace_objects.create(
        type="user", user=user, organization=organization, workspace=ws_b
    )
    api_client.credentials(
        HTTP_X_API_KEY=key_b.api_key, HTTP_X_SECRET_KEY=key_b.secret_key
    )
    resp_b = api_client.post(
        PREVIEW_URL,
        _preview_payload(dataset_b, "ws-a-private-preview-model"),
        format="json",
    )
    assert resp_b.status_code == 400, resp_b.json()
    assert "not available" in str(resp_b.json()).lower()
    provider.assert_not_called()

    key_a = OrgApiKey.no_workspace_objects.create(
        type="user", user=user, organization=organization, workspace=workspace
    )
    api_client.credentials(
        HTTP_X_API_KEY=key_a.api_key, HTTP_X_SECRET_KEY=key_a.secret_key
    )
    resp_a = api_client.post(
        PREVIEW_URL,
        _preview_payload(dataset_a, "ws-a-private-preview-model"),
        format="json",
    )
    assert resp_a.status_code == 200, resp_a.json()
    assert resp_a.json()["result"]["responses"] == [COMPLETED]
    provider.assert_called_once()
    assert provider.call_args.kwargs["api_key"] == ws_a_key


def test_preview_nondefault_workspace_inherits_org_level_custom_model(
    api_client, organization, user, monkeypatch
):
    provider = MagicMock(return_value=_completion())
    monkeypatch.setattr(litellm, "completion", provider)

    ws_b = _create_workspace(organization, user, "Org Fallback Preview WS B")
    org_key = "sk-synthetic-org-preview-custom"
    _create_custom_model(
        organization,
        None,
        user,
        "org-shared-preview-model",
        "openai",
        {"api_key": org_key},
    )
    dataset_b = _create_dataset(organization, ws_b, "WS B fallback dataset")

    # With no ambient workspace bound (org-level API key), workspace B's
    # dataset still must not resolve workspace A's custom model.
    org_api_key = OrgApiKey.no_workspace_objects.create(
        type="user", user=user, organization=organization, workspace=None
    )
    api_client.credentials(
        HTTP_X_API_KEY=org_api_key.api_key, HTTP_X_SECRET_KEY=org_api_key.secret_key
    )
    clear_workspace_context()
    resp_b_no_ambient = api_client.post(
        PREVIEW_URL,
        _preview_payload(dataset_b, "ws-a-private-preview-model"),
        format="json",
    )
    assert resp_b_no_ambient.status_code == 400, resp_b_no_ambient.json()
    assert "not available" in str(resp_b_no_ambient.json()).lower()
    provider.assert_not_called()

    key_b = OrgApiKey.no_workspace_objects.create(
        type="user", user=user, organization=organization, workspace=ws_b
    )
    api_client.credentials(
        HTTP_X_API_KEY=key_b.api_key, HTTP_X_SECRET_KEY=key_b.secret_key
    )
    response = api_client.post(
        PREVIEW_URL,
        _preview_payload(dataset_b, "org-shared-preview-model"),
        format="json",
    )
    assert response.status_code == 200, response.json()
    assert response.json()["result"]["responses"] == [COMPLETED]
    provider.assert_called_once()
    assert provider.call_args.kwargs["api_key"] == org_key


def test_run_prompt_worker_never_leaks_sibling_custom_model(
    organization, user, monkeypatch
):
    provider = MagicMock(return_value=_completion())
    monkeypatch.setattr(litellm, "completion", provider)

    ws_a = _create_workspace(organization, user, "Worker WS A")
    ws_b = _create_workspace(organization, user, "Worker WS B")
    ws_a_key = "sk-synthetic-worker-ws-a"
    _create_custom_model(
        organization,
        ws_a,
        user,
        "ws-a-worker-only-model",
        "openai",
        {"api_key": ws_a_key},
    )
    ApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=ws_b,
        provider="openai",
        key="sk-synthetic-worker-ws-b-openai",
        user=user,
    )

    clear_workspace_context()
    try:
        with pytest.raises(UnavailableModelError):
            _make_run_prompt(
                "ws-a-worker-only-model", organization.id, ws_b.id
            ).litellm_response()
        provider.assert_not_called()

        text, _meta = _make_run_prompt(
            "ws-a-worker-only-model", organization.id, ws_a.id
        ).litellm_response()
    finally:
        clear_workspace_context()

    assert text == COMPLETED
    provider.assert_called_once()
    assert provider.call_args.kwargs["api_key"] == ws_a_key


def test_run_prompt_worker_sibling_custom_endpoint_cannot_hijack_catalog_model(
    organization, user, monkeypatch
):
    provider = MagicMock(return_value=_completion())
    monkeypatch.setattr(litellm, "completion", provider)

    def fail_custom_http(*_args, **_kwargs):
        raise AssertionError("Sibling workspace custom endpoint must not be called")

    monkeypatch.setattr(requests, "post", fail_custom_http)
    monkeypatch.setattr(
        "agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers."
        "custom_model_handler.post_custom_endpoint",
        fail_custom_http,
    )

    ws_a = _create_workspace(organization, user, "Endpoint WS A")
    ws_b = _create_workspace(organization, user, "Endpoint WS B")
    _create_custom_model(
        organization,
        ws_a,
        user,
        "gpt-4o",
        "custom",
        {
            "api_base": "https://ws-a-custom.example.test/v1/chat",
            "headers": {"Authorization": "Bearer synthetic-ws-a-token"},
        },
    )
    ws_b_key = "sk-synthetic-ws-b-catalog-key"
    ApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=ws_b,
        provider="openai",
        key=ws_b_key,
        user=user,
    )

    clear_workspace_context()
    try:
        text, _meta = _make_run_prompt(
            "gpt-4o", organization.id, ws_b.id
        ).litellm_response()
    finally:
        clear_workspace_context()

    assert text == COMPLETED
    provider.assert_called_once()
    assert provider.call_args.kwargs["api_key"] == ws_b_key


def test_evaluator_credentials_never_cross_workspaces_or_shadow_provider(
    organization, user
):
    ws_a = _create_workspace(organization, user, "Eval WS A")
    ws_b = _create_workspace(organization, user, "Eval WS B")
    ws_a_creds = {"api_key": "sk-synthetic-eval-ws-a-anthropic"}
    _create_custom_model(organization, ws_a, user, "gpt-4o", "anthropic", ws_a_creds)
    ws_b_key = "sk-synthetic-eval-ws-b-openai"
    ApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=ws_b,
        provider="openai",
        key=ws_b_key,
        user=user,
    )

    clear_workspace_context()
    try:
        key_b, provider_b = _get_credentials("gpt-4o", organization.id, ws_b.id)
        key_a, provider_a = _get_credentials("gpt-4o", organization.id, ws_a.id)
    finally:
        clear_workspace_context()

    assert key_b == ws_b_key
    assert provider_b == "openai"
    assert key_a == ws_a_creds
    assert provider_a == "anthropic"


def test_custom_model_scope_boundaries_without_workspace_on_init(
    organization, user, workspace
):
    ws_a = _create_workspace(organization, user, "Boundary WS A")
    ws_b = _create_workspace(organization, user, "Boundary WS B")
    inactive_ws = _create_workspace(
        organization, user, "Inactive Boundary WS", is_active=False
    )
    deleted_ws = _create_workspace(
        organization, user, "Deleted Boundary WS", deleted=True
    )
    other_org = Organization.objects.create(name="Foreign Boundary Org")
    foreign_ws = _create_workspace(other_org, user, "Foreign Org WS")

    default_creds = {"api_key": "sk-synthetic-default-ws-only"}
    _create_custom_model(
        organization, workspace, user, "default-ws-model", "openai", default_creds
    )
    ws_a_creds = {"api_key": "sk-synthetic-ws-a-only"}
    _create_custom_model(
        organization, ws_a, user, "nondefault-ws-a-model", "openai", ws_a_creds
    )
    org_creds = {"api_key": "sk-synthetic-org-fallback-only"}
    _create_custom_model(
        organization, None, user, "org-fallback-model", "openai", org_creds
    )
    shadow_creds = {"api_key": "sk-synthetic-ws-a-shadow-anthropic"}
    _create_custom_model(organization, ws_a, user, "gpt-4o", "anthropic", shadow_creds)
    ws_b_openai_key = "sk-synthetic-ws-b-openai"
    ApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=ws_b,
        provider="openai",
        key=ws_b_openai_key,
        user=user,
    )

    clear_workspace_context()
    try:
        # Non-default workspace B never inherits default workspace's custom model.
        mgr_default = LiteLLMModelManager(
            "default-ws-model", organization_id=organization.id
        )
        with pytest.raises(UnavailableModelError):
            mgr_default.get_api_key(organization.id, workspace_id=ws_b.id)
        resolved_default = mgr_default.get_api_key(
            organization.id, workspace_id=workspace.id
        )
        assert resolved_default == default_creds

        # Omitted workspace_id never resolves a non-default workspace's custom model.
        mgr_ws_a = LiteLLMModelManager(
            "nondefault-ws-a-model", organization_id=organization.id
        )
        with pytest.raises(UnavailableModelError):
            mgr_ws_a.get_api_key(organization.id)
        assert mgr_ws_a.get_api_key(organization.id, workspace_id=ws_a.id) == ws_a_creds

        # Org-level custom model requires an active, non-deleted same-org workspace.
        mgr_org = LiteLLMModelManager(
            "org-fallback-model", organization_id=organization.id
        )
        assert mgr_org.get_api_key(organization.id, workspace_id=ws_b.id) == org_creds
        for blocked_ws in (inactive_ws, deleted_ws, foreign_ws):
            with pytest.raises(UnavailableModelError):
                mgr_org.get_api_key(organization.id, workspace_id=blocked_ws.id)

        # Even when LiteLLMModelManager is constructed without workspace_id,
        # Workspace A's custom "gpt-4o" cannot shadow Workspace B's catalog key.
        mgr_shadow = LiteLLMModelManager("gpt-4o", organization_id=organization.id)
        resolved_shadow = mgr_shadow.get_api_key(organization.id, workspace_id=ws_b.id)
        assert resolved_shadow == ws_b_openai_key
        assert mgr_shadow.credential_provider == "openai"

        # Ambient workspace mismatch fails closed without returning either workspace.
        set_workspace_context(workspace=ws_a, organization=organization, user=user)
        with pytest.raises(UnavailableModelError):
            mgr_ws_a.get_api_key(organization.id, workspace_id=ws_b.id)
        with pytest.raises(MissingProviderKeyError):
            mgr_shadow.get_api_key(organization.id, workspace_id=ws_b.id)

        # Requests marked no_workspace_access fail closed even on org-level rows.
        set_workspace_context(
            workspace=None,
            organization=organization,
            user=user,
            no_workspace_access=True,
        )
        with pytest.raises(UnavailableModelError):
            mgr_org.get_api_key(organization.id)
    finally:
        clear_workspace_context()


def test_edit_custom_model_keeps_org_level_workspace_none(
    api_client, organization, user, workspace
):
    org_model = _create_custom_model(
        organization,
        None,
        user,
        "org-shared-editable-model",
        "openai",
        {"api_key": "sk-synthetic-org-editable"},
    )
    previous = org_model.created_at - timedelta(days=1)
    CustomAIModel.no_workspace_objects.filter(pk=org_model.pk).update(
        updated_at=previous
    )
    key_default = OrgApiKey.no_workspace_objects.create(
        type="user", user=user, organization=organization, workspace=workspace
    )
    api_client.credentials(
        HTTP_X_API_KEY=key_default.api_key, HTTP_X_SECRET_KEY=key_default.secret_key
    )
    resp = api_client.patch(
        "/model-hub/custom_models/edit/",
        {
            "id": str(org_model.id),
            "input_token_cost": 12.5,
            "output_token_cost": 25.0,
        },
        format="json",
    )
    assert resp.status_code == 200, resp.json()
    refreshed = CustomAIModel.no_workspace_objects.get(id=org_model.id)
    assert refreshed.workspace_id is None
    assert refreshed.updated_at > previous
    assert refreshed.input_token_cost == 12.5
    assert refreshed.output_token_cost == 25.0


def test_org_level_custom_endpoint_handler_and_cost_from_nondefault_workspace(
    organization, user, monkeypatch
):
    ws_b = _create_workspace(organization, user, "Custom Handler WS B")
    org_model = CustomAIModel.no_workspace_objects.create(
        organization=organization,
        workspace=None,
        user=user,
        user_model_id="org-custom-endpoint-model",
        provider="custom",
        input_token_cost=10.0,
        output_token_cost=20.0,
        key_config={
            "api_base": "https://org-custom.example.test/v1/chat",
            "headers": {"Authorization": "Bearer synthetic-org-token"},
        },
    )
    fake_resp = MagicMock()
    fake_resp.status_code = 200
    fake_resp.json.return_value = {
        "choices": [{"message": {"content": COMPLETED}}],
        "usage": {"prompt_tokens": 1000, "completion_tokens": 500},
    }
    fake_resp.text = '{"choices":[{"message":{"content":"completed"}}]}'
    mock_post = MagicMock(return_value=fake_resp)
    monkeypatch.setattr(
        "agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers."
        "custom_model_handler.post_custom_endpoint",
        mock_post,
    )

    set_workspace_context(workspace=ws_b, organization=organization, user=user)
    try:
        text, value_info = _make_run_prompt(
            org_model.user_model_id, organization.id, ws_b.id
        ).litellm_response()
    finally:
        clear_workspace_context()

    assert text == COMPLETED
    mock_post.assert_called_once()
    assert value_info.get("cost", 0) > 0


def test_is_model_in_catalog_accepts_org_level_and_rejects_sibling_custom_model(
    organization, user
):
    from model_hub.utils.llm_providers import is_model_in_catalog

    ws_a = _create_workspace(organization, user, "Catalog WS A")
    ws_b = _create_workspace(organization, user, "Catalog WS B")
    _create_custom_model(
        organization,
        None,
        user,
        "org-catalog-custom-model",
        "custom",
        {"api_base": "https://org-catalog.example.test/v1/chat", "headers": {}},
    )
    _create_custom_model(
        organization,
        ws_a,
        user,
        "ws-a-catalog-private-model",
        "custom",
        {"api_base": "https://ws-a-catalog.example.test/v1/chat", "headers": {}},
    )

    set_workspace_context(workspace=ws_b, organization=organization, user=user)
    try:
        assert (
            is_model_in_catalog(
                "org-catalog-custom-model",
                organization_id=organization.id,
                workspace_id=ws_b.id,
            )
            is True
        )
        assert (
            is_model_in_catalog(
                "ws-a-catalog-private-model",
                organization_id=organization.id,
                workspace_id=ws_b.id,
            )
            is False
        )
    finally:
        clear_workspace_context()


def test_catalog_chat_row_custom_model_query_count(organization, user, monkeypatch):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    provider = MagicMock(return_value=_completion())
    monkeypatch.setattr(litellm, "completion", provider)

    ws_b = _create_workspace(organization, user, "Query Count WS B")
    ApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=ws_b,
        provider="openai",
        key="sk-synthetic-query-count-openai",
        user=user,
    )

    clear_workspace_context()
    try:
        with CaptureQueriesContext(connection) as ctx:
            text, _meta = _make_run_prompt(
                "gpt-4o", organization.id, ws_b.id
            ).litellm_response()
    finally:
        clear_workspace_context()

    assert text == COMPLETED
    custom_table = CustomAIModel._meta.db_table
    custom_queries = [
        q["sql"] for q in ctx.captured_queries if custom_table in q["sql"]
    ]
    assert len(custom_queries) <= 2, (
        f"Expected <=2 custom model queries, got {len(custom_queries)}"
    )


def test_evaluate_condition_never_falls_back_to_workspaceless_run_prompt(
    organization, user, monkeypatch
):
    from types import SimpleNamespace

    from model_hub.views import develop_dataset as dd_views

    ws_b = _create_workspace(organization, user, "Condition WS B")
    calls = []

    def failing_run_prompt(*args, **kwargs):
        calls.append(kwargs)
        raise RuntimeError("simulated RunPrompt init failure")

    monkeypatch.setattr(dd_views, "RunPrompt", failing_run_prompt)

    fake_row = SimpleNamespace(
        dataset=SimpleNamespace(organization=organization, workspace=ws_b)
    )
    view = dd_views.ConditionalColumnView()
    result = view._evaluate_condition("1 == 1", fake_row, org_id=organization.id)

    assert result is False
    assert len(calls) == 1
    assert calls[0]["workspace_id"] == ws_b.id


def test_custom_model_rejects_inactive_deleted_foreign_and_soft_deleted(
    organization, user
):
    ws_active = _create_workspace(organization, user, "Blocked Active WS")
    ws_inactive = _create_workspace(
        organization, user, "Blocked Inactive WS", is_active=False
    )
    ws_deleted = _create_workspace(
        organization, user, "Blocked Deleted WS", deleted=True
    )
    other_org = Organization.objects.create(name="Blocked Other Org")
    ws_other_org = _create_workspace(other_org, user, "Blocked Other Org WS")

    _create_custom_model(
        organization,
        ws_inactive,
        user,
        "inactive-ws-model",
        "openai",
        {"api_key": "sk-synthetic-inactive-ws"},
    )
    _create_custom_model(
        organization,
        ws_deleted,
        user,
        "deleted-ws-model",
        "openai",
        {"api_key": "sk-synthetic-deleted-ws"},
    )
    _create_custom_model(
        other_org,
        ws_other_org,
        user,
        "cross-org-same-name",
        "openai",
        {"api_key": "sk-synthetic-other-org"},
    )
    soft_deleted = _create_custom_model(
        organization,
        ws_active,
        user,
        "soft-deleted-model",
        "openai",
        {"api_key": "sk-synthetic-soft-deleted"},
    )
    CustomAIModel.no_workspace_objects.filter(id=soft_deleted.id).update(deleted=True)

    _create_custom_model(
        organization,
        ws_active,
        user,
        "active-ws-model",
        "openai",
        {"api_key": "sk-synthetic-active-ws"},
    )

    clear_workspace_context()
    try:
        # 1. Model in inactive workspace, called with that workspace.
        with pytest.raises(UnavailableModelError):
            LiteLLMModelManager(
                "inactive-ws-model",
                organization_id=organization.id,
                workspace_id=ws_inactive.id,
            ).get_api_key(organization.id, workspace_id=ws_inactive.id)

        # 2. Model in deleted workspace, called with that workspace.
        with pytest.raises(UnavailableModelError):
            LiteLLMModelManager(
                "deleted-ws-model",
                organization_id=organization.id,
                workspace_id=ws_deleted.id,
            ).get_api_key(organization.id, workspace_id=ws_deleted.id)

        # 3. Same-name model in another org.
        with pytest.raises(UnavailableModelError):
            LiteLLMModelManager(
                "cross-org-same-name",
                organization_id=organization.id,
                workspace_id=ws_active.id,
            ).get_api_key(organization.id, workspace_id=ws_active.id)

        # 4. Soft-deleted custom model row.
        with pytest.raises(UnavailableModelError):
            LiteLLMModelManager(
                "soft-deleted-model",
                organization_id=organization.id,
                workspace_id=ws_active.id,
            ).get_api_key(organization.id, workspace_id=ws_active.id)

        # 5. Ambient workspace from another org fails closed.
        set_workspace_context(workspace=ws_other_org, organization=other_org, user=user)
        with pytest.raises(UnavailableModelError):
            LiteLLMModelManager(
                "active-ws-model",
                organization_id=organization.id,
                workspace_id=ws_active.id,
            ).get_api_key(organization.id, workspace_id=ws_active.id)
    finally:
        clear_workspace_context()


def test_model_manager_without_workspace_does_not_list_nondefault_workspace_models(
    organization, user
):
    ws_b = _create_workspace(organization, user, "No-WS List Private WS B")
    _create_custom_model(
        organization,
        ws_b,
        user,
        "ws-b-private-list-model",
        "openai",
        {"api_key": "sk-synthetic-ws-b-list"},
    )
    clear_workspace_context()
    try:
        mgr = LiteLLMModelManager(None, organization_id=organization.id)
    finally:
        clear_workspace_context()

    names = {m["model_name"] for m in mgr.models}
    assert "ws-b-private-list-model" not in names
