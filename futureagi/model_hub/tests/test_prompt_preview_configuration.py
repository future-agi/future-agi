"""Preview setup failures reject early; mid-run failures retain completed work.

Exercise the real catalog, credential lookup, prompt execution and API envelope;
only outbound completions are mocked in the configuration regression cases.
"""

from unittest.mock import MagicMock

import litellm
import pytest
from structlog.testing import capture_logs

from accounts.models import OrgApiKey
from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from agentic_eval.core_evals.run_prompt.litellm_models import (
    LiteLLMModelManager,
    MissingProviderKeyError,
)
from model_hub.models.api_key import ApiKey
from model_hub.models.custom_models import CustomAIModel
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.views import run_prompt
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    get_current_workspace,
)

pytestmark = pytest.mark.django_db

URL = "/model-hub/develops/preview_run_prompt_column/"
MODELS_LIST_URL = "/model-hub/api/models_list/"
PROMPT_OPTIONS_URL = "/model-hub/develops/retrieve_run_prompt_options/"
MODEL = "gpt-4o-mini"
PROVIDER_KEY = "synthetic-preview-key-never-sent"
COMPLETED = "Completed preview output"
MISSING_KEY_MESSAGE = (
    "API key not configured for openai. Please add your API key in settings."
)


@pytest.fixture
def preview_dataset(organization, workspace):
    dataset = Dataset.objects.create(
        name="Preview configuration fixture",
        organization=organization,
        workspace=workspace,
    )
    Row.objects.bulk_create([Row(dataset=dataset, order=i) for i in range(3)])
    return dataset


@pytest.fixture
def provider_key(organization, workspace):
    # A real workspace credential, with no organization fallback.
    assert not ApiKey.objects.filter(
        organization=organization, provider="openai"
    ).exists()
    return ApiKey.objects.create(
        organization=organization,
        workspace=workspace,
        provider="openai",
        key=PROVIDER_KEY,
    )


def payload(dataset, *, model=MODEL, rows=1):
    config = {
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "Say hello"}]}
        ],
        "output_format": "string",
    }
    if model is not None:
        config["model"] = model
    return {
        "dataset_id": str(dataset.id),
        "name": "Preview fixture",
        "first_n_rows": rows,
        "config": config,
    }


def completion(text=COMPLETED):
    return litellm.ModelResponse(
        id="synthetic-preview-completion",
        model=MODEL,
        choices=[
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": text},
            }
        ],
        usage={"prompt_tokens": 4, "completion_tokens": 5, "total_tokens": 9},
    )


@pytest.fixture
def provider(monkeypatch):
    mock = MagicMock(return_value=completion())
    monkeypatch.setattr(litellm, "completion", mock)
    return mock


def assert_no_error_logs(logs):
    assert not [
        event
        for event in logs
        if event.get("log_level") in {"error", "exception", "critical"}
    ]


@pytest.mark.parametrize(
    "model",
    ["not-a-catalog-model", "", "   ", None, "perplexity/pplx-7b-chat"],
    ids=["unknown", "blank", "whitespace", "omitted", "retired"],
)
def test_unavailable_model_is_actionable_client_error(
    auth_client, preview_dataset, provider_key, provider, model
):
    with capture_logs() as logs:
        response = auth_client.post(
            URL, payload(preview_dataset, model=model), format="json"
        )

    provider.assert_not_called()
    assert response.status_code == 400, response.json()
    body = str(response.json())
    message = body.lower()
    assert "model" in message
    assert "choose" in message and "supported" in message
    if model and model.strip():
        # The response names the model that is missing from the catalog.
        assert f"Model '{model}' is not available" in body, body
    else:
        # Nothing to name: no empty quoted model name in the message.
        assert "The selected model is not available" in body, body
    assert_no_error_logs(logs)


@pytest.mark.parametrize("rows", [1, 3])
def test_supported_model_preserves_generated_rows(
    auth_client, preview_dataset, provider_key, provider, rows
):
    with capture_logs() as logs:
        response = auth_client.post(
            URL, payload(preview_dataset, rows=rows), format="json"
        )

    assert response.status_code == 200, response.json()
    assert response.json()["result"]["responses"] == [COMPLETED] * rows
    assert provider.call_count == rows
    for call in provider.call_args_list:
        assert call.kwargs["api_key"] == PROVIDER_KEY
    assert_no_error_logs(logs)


@pytest.mark.parametrize("template_format", [None, "mustache", "f-string", "jinja2"])
def test_preview_renders_with_default_template_format(
    auth_client,
    preview_dataset,
    provider_key,
    provider,
    monkeypatch,
    template_format,
) -> None:
    # Preview renders every prompt with the default Jinja renderer, whatever
    # template format the request names, so the Jinja character limit applies.
    monkeypatch.setattr(run_prompt, "_MAX_JINJA_RENDER_CHARS", 8)
    body = payload(preview_dataset)
    if template_format is not None:
        body["config"]["run_prompt_config"] = {"template_format": template_format}
    body["config"]["messages"][0]["content"][0]["text"] = "abcdefghi"

    with capture_logs() as logs:
        response = auth_client.post(URL, body, format="json")

    assert response.status_code == 200, response.json()
    assert response.json()["result"]["responses"] == ["Prompt exceeds 8 characters."]
    provider.assert_not_called()
    assert_no_error_logs(logs)


@pytest.mark.parametrize("rows,completed_rows", [(2, 1), (3, 1), (3, 2)])
def test_midrun_key_removal_preserves_completed_preview(
    auth_client, preview_dataset, provider_key, provider, rows, completed_rows
):
    def complete_then_remove_connection(**kwargs):
        # Delete the real connection after a completed provider call, before the
        # next row resolves its credentials. No resolver exception is injected.
        result = completion(f"{COMPLETED} {provider.call_count}")
        if provider.call_count == completed_rows:
            provider_key.delete()
        return result

    provider.side_effect = complete_then_remove_connection
    with capture_logs() as logs:
        response = auth_client.post(
            URL, payload(preview_dataset, rows=rows), format="json"
        )

    assert ApiKey.all_objects.get(pk=provider_key.pk).deleted is True
    assert provider.call_count == completed_rows
    assert response.status_code == 200, response.json()
    result = response.json()["result"]
    assert set(result) == {"responses", "token_usage", "cost"}
    assert result["responses"] == [
        f"{COMPLETED} {i}" for i in range(1, completed_rows + 1)
    ] + [f"Error: {MISSING_KEY_MESSAGE}"] * (rows - completed_rows)
    # Preserve the existing last-completed-row usage contract on early stop.
    assert result["token_usage"]["total_tokens"] == 9
    assert_no_error_logs(logs)
    assert len([event for event in logs if event.get("log_level") == "warning"]) == 1


def test_key_removed_after_preflight_marks_all_rows_without_provider_calls(
    auth_client, preview_dataset, provider_key, provider, monkeypatch
):
    resolve_key = LiteLLMModelManager.get_api_key

    def resolve_then_remove_connection(manager, *args, **kwargs):
        key = resolve_key(manager, *args, **kwargs)
        provider_key.delete()
        return key

    monkeypatch.setattr(
        LiteLLMModelManager, "get_api_key", resolve_then_remove_connection
    )
    with capture_logs() as logs:
        response = auth_client.post(
            URL, payload(preview_dataset, rows=3), format="json"
        )

    assert response.status_code == 200, response.json()
    assert response.json()["result"] == {
        "responses": [f"Error: {MISSING_KEY_MESSAGE}"] * 3,
        "token_usage": {},
        "cost": {},
    }
    provider.assert_not_called()
    assert_no_error_logs(logs)


def test_missing_key_preflight_rejects_without_provider_calls(
    auth_client, preview_dataset, provider
):
    with capture_logs() as logs:
        response = auth_client.post(
            URL, payload(preview_dataset, rows=3), format="json"
        )

    assert response.status_code == 400, response.json()
    assert MISSING_KEY_MESSAGE in str(response.json())
    provider.assert_not_called()
    assert_no_error_logs(logs)


def test_midrun_key_removal_uses_existing_organization_fallback(
    auth_client, preview_dataset, provider_key, provider, organization
):
    fallback_key = "synthetic-preview-fallback-key"
    fallback = ApiKey.objects.create(
        organization=organization, provider="openai", key=fallback_key
    )
    # The workspace context signal fills unset workspaces on create. Restore
    # an organization-scoped record without firing that signal again.
    ApiKey.objects.filter(pk=fallback.pk).update(workspace=None)

    def complete_then_remove_workspace_connection(**kwargs):
        if provider.call_count == 1:
            provider_key.delete()
        return completion()

    provider.side_effect = complete_then_remove_workspace_connection
    response = auth_client.post(URL, payload(preview_dataset, rows=3), format="json")

    assert response.status_code == 200, response.json()
    assert response.json()["result"]["responses"] == [COMPLETED] * 3
    assert [call.kwargs["api_key"] for call in provider.call_args_list] == [
        PROVIDER_KEY,
        fallback_key,
        fallback_key,
    ]


@pytest.mark.parametrize("keys", ["organization", "both", "sibling"])
def test_preview_key_precedence_in_authenticated_nondefault_workspace(
    api_client, organization, user, workspace, provider, keys
):
    selected = Workspace.objects.create(
        name="Preview workspace", organization=organization, created_by=user
    )
    assert not selected.is_default and user.can_write_to_workspace(selected)
    dataset = Dataset.objects.create(
        name="One-row preview", organization=organization, workspace=selected
    )
    Row.objects.bulk_create([Row(dataset=dataset, order=0)])
    auth_key = OrgApiKey.objects.create(
        type="user", user=user, organization=organization, workspace=selected
    )
    api_client.credentials(
        HTTP_X_API_KEY=auth_key.api_key, HTTP_X_SECRET_KEY=auth_key.secret_key
    )

    org_key = "synthetic-preview-org-key"
    if keys == "sibling":
        ApiKey.objects.create(
            organization=organization,
            workspace=workspace,
            provider="openai",
            key="synthetic-sibling-key",
        )
    else:
        fallback = ApiKey.objects.create(
            organization=organization, provider="openai", key=org_key
        )
        # Persist an org key independently of the fixture's auto-assign signal.
        saved = ApiKey.no_workspace_objects.filter(pk=fallback.pk)
        saved.update(workspace=None)
        assert saved.filter(workspace__isnull=True).exists()
        if keys == "both":
            ApiKey.objects.create(
                organization=organization,
                workspace=selected,
                provider="openai",
                key=PROVIDER_KEY,
            )

    response = api_client.post(URL, payload(dataset), format="json")

    if keys == "sibling":
        assert response.status_code == 400, response.json()
        assert MISSING_KEY_MESSAGE in str(response.json())
        provider.assert_not_called()
    else:
        assert response.status_code == 200, response.json()
        assert response.json()["result"]["responses"] == [COMPLETED]
        provider.assert_called_once()
        expected = org_key if keys == "organization" else PROVIDER_KEY
        assert provider.call_args.kwargs["api_key"] == expected


def test_custom_model_uses_its_own_credentials(
    auth_client, preview_dataset, provider, organization, workspace
):
    model = "synthetic-custom-preview-model"
    CustomAIModel.objects.create(
        user_model_id=model,
        provider="openai",
        input_token_cost=0.01,
        output_token_cost=0.02,
        organization=organization,
        workspace=workspace,
        key_config={"api_key": PROVIDER_KEY},
    )
    response = auth_client.post(
        URL, payload(preview_dataset, model=model), format="json"
    )

    assert response.status_code == 200, response.json()
    assert response.json()["result"]["responses"] == [COMPLETED]
    provider.assert_called_once()
    assert provider.call_args.kwargs["api_key"] == PROVIDER_KEY


def test_unexpected_preflight_value_error_remains_server_error(
    auth_client, preview_dataset, provider, monkeypatch
):
    def unexpected_failure(*args, **kwargs):
        raise ValueError("Unexpected resolver failure")

    monkeypatch.setattr(LiteLLMModelManager, "get_provider", unexpected_failure)
    with capture_logs() as logs:
        response = auth_client.post(URL, payload(preview_dataset), format="json")

    assert response.status_code == 500, response.json()
    assert response.json()["code"] == "server_error"
    provider.assert_not_called()
    assert len([event for event in logs if event.get("exc_info")]) == 1


@pytest.mark.parametrize("keys", ["organization", "both", "sibling", "empty_override"])
def test_preview_model_pickers_match_nondefault_workspace_key_availability(
    api_client, organization, user, workspace, provider, keys
):
    selected = Workspace.objects.create(
        name="Picker preview workspace", organization=organization, created_by=user
    )
    assert not selected.is_default and user.can_write_to_workspace(selected)
    dataset = Dataset.objects.create(
        name="Picker preview dataset", organization=organization, workspace=selected
    )
    Row.objects.bulk_create([Row(dataset=dataset, order=0)])
    auth_key = OrgApiKey.objects.create(
        type="user", user=user, organization=organization, workspace=selected
    )
    api_client.credentials(
        HTTP_X_API_KEY=auth_key.api_key, HTTP_X_SECRET_KEY=auth_key.secret_key
    )

    org_key = "synthetic-picker-org-key"
    if keys == "sibling":
        ApiKey.objects.create(
            organization=organization,
            workspace=workspace,
            provider="openai",
            key="synthetic-picker-sibling-key",
        )
    else:
        fallback = ApiKey.objects.create(
            organization=organization, provider="openai", key=org_key
        )
        saved = ApiKey.no_workspace_objects.filter(pk=fallback.pk)
        saved.update(workspace=None)
        assert saved.filter(workspace__isnull=True).exists()
        if keys == "both":
            ApiKey.objects.create(
                organization=organization,
                workspace=selected,
                provider="openai",
                key=PROVIDER_KEY,
            )
        elif keys == "empty_override":
            ApiKey.objects.create(
                organization=organization,
                workspace=selected,
                provider="openai",
            )

    expected_available = keys in {"organization", "both"}

    list_response = api_client.get(MODELS_LIST_URL, {"name": MODEL})
    assert list_response.status_code == 200, list_response.json()
    list_body = list_response.json()
    assert len(list_body["results"]) == 1
    assert list_body["results"][0]["model_name"] == MODEL
    assert list_body["results"][0]["is_available"] is expected_available
    assert org_key not in str(list_body)
    assert PROVIDER_KEY not in str(list_body)

    options_response = api_client.get(PROMPT_OPTIONS_URL)
    assert options_response.status_code == 200, options_response.json()
    options_body = options_response.json()
    option_model = next(
        model
        for model in options_body["result"]["models"]
        if model["model_name"] == MODEL
    )
    assert option_model["is_available"] is expected_available
    assert org_key not in str(options_body)
    assert PROVIDER_KEY not in str(options_body)

    preview_response = api_client.post(URL, payload(dataset), format="json")
    if expected_available:
        assert preview_response.status_code == 200, preview_response.json()
        assert preview_response.json()["result"]["responses"] == [COMPLETED]
        provider.assert_called_once()
        expected_key = org_key if keys == "organization" else PROVIDER_KEY
        assert provider.call_args.kwargs["api_key"] == expected_key
    else:
        assert preview_response.status_code == 400, preview_response.json()
        assert MISSING_KEY_MESSAGE in str(preview_response.json())
        provider.assert_not_called()


@pytest.mark.parametrize(
    "case",
    [
        "inactive_workspace",
        "deleted_workspace",
        "foreign_workspace",
        "other_provider",
    ],
)
def test_org_key_fallback_rejects_unusable_workspaces_and_other_providers(
    organization, user, workspace, case
):
    org_key = "synthetic-org-fallback-guard-key"
    clear_workspace_context()
    key_provider = "anthropic" if case == "other_provider" else "openai"
    fallback = ApiKey.no_workspace_objects.create(
        organization=organization,
        provider=key_provider,
        key=org_key,
    )
    ApiKey.no_workspace_objects.filter(pk=fallback.pk).update(workspace=None)
    assert ApiKey.no_workspace_objects.filter(
        pk=fallback.pk, workspace__isnull=True
    ).exists()

    # Positive control: the organization key is valid for an active workspace.
    if case == "other_provider":
        resolved = LiteLLMModelManager(MODEL).get_provider_api_key(
            organization.id, "anthropic", workspace_id=workspace.id
        )
    else:
        resolved = LiteLLMModelManager(MODEL).get_api_key(
            organization.id, workspace_id=workspace.id
        )
    assert resolved == org_key

    if case == "inactive_workspace":
        target = Workspace.no_workspace_objects.create(
            name="Inactive fallback workspace",
            organization=organization,
            is_active=False,
            created_by=user,
        )
    elif case == "deleted_workspace":
        target = Workspace.no_workspace_objects.create(
            name="Deleted fallback workspace",
            organization=organization,
            is_active=True,
            created_by=user,
        )
        target.delete()
        assert Workspace.all_objects.get(pk=target.pk).deleted is True
    elif case == "foreign_workspace":
        foreign_org = Organization.objects.create(name="Foreign Fallback Organization")
        target = Workspace.no_workspace_objects.create(
            name="Foreign fallback workspace",
            organization=foreign_org,
            is_active=True,
            created_by=user,
        )
    else:
        target = Workspace.no_workspace_objects.create(
            name="Other provider fallback workspace",
            organization=organization,
            is_active=True,
            created_by=user,
        )

    assert get_current_workspace() is None
    with pytest.raises(MissingProviderKeyError) as raised:
        LiteLLMModelManager(MODEL).get_api_key(organization.id, workspace_id=target.id)
    assert raised.value.provider == "openai"

    available = LiteLLMModelManager.get_available_providers(
        organization.id, workspace_id=target.id
    )
    if case == "other_provider":
        assert "openai" not in available
        assert "anthropic" in available
    else:
        assert available == set()


def test_preview_rejects_other_provider_organization_key_in_nondefault_workspace(
    api_client, organization, user, provider
):
    selected = Workspace.objects.create(
        name="Other provider preview workspace",
        organization=organization,
        created_by=user,
    )
    dataset = Dataset.objects.create(
        name="Other provider preview dataset",
        organization=organization,
        workspace=selected,
    )
    Row.objects.bulk_create([Row(dataset=dataset, order=0)])
    auth_key = OrgApiKey.objects.create(
        type="user", user=user, organization=organization, workspace=selected
    )
    api_client.credentials(
        HTTP_X_API_KEY=auth_key.api_key, HTTP_X_SECRET_KEY=auth_key.secret_key
    )

    fallback = ApiKey.objects.create(
        organization=organization,
        provider="anthropic",
        key="synthetic-anthropic-org-key",
    )
    ApiKey.no_workspace_objects.filter(pk=fallback.pk).update(workspace=None)

    list_response = api_client.get(MODELS_LIST_URL, {"name": MODEL})
    assert list_response.status_code == 200, list_response.json()
    assert list_response.json()["results"][0]["is_available"] is False

    preview_response = api_client.post(URL, payload(dataset), format="json")
    assert preview_response.status_code == 400, preview_response.json()
    assert MISSING_KEY_MESSAGE in str(preview_response.json())
    provider.assert_not_called()
