"""Settings > AI Providers and the readers of saved keys see AI Gateway keys."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from rest_framework.exceptions import PermissionDenied

from accounts.models.workspace import Workspace
from agentcc.models.provider_credential import AgentccProviderCredential
from agentic_eval.core_evals.run_prompt.litellm_models import LiteLLMModelManager
from integrations.services.credentials import CredentialManager
from model_hub.models.api_key import ApiKey, validate_model_provider_choice
from model_hub.models.choices import LiteLlmModelProvider
from model_hub.models.develop_dataset import Dataset
from model_hub.selectors.decision_models import get_decision_catalog
from model_hub.services.gateway_provider_keys import gateway_provider_connected
from model_hub.services.huggingface_access import organization_hub_token
from model_hub.utils import secret_scope
from model_hub.views import develop_dataset, dynamic_columns
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.temporal.experiments.provider_policy import _takes_own_key

pytestmark = pytest.mark.django_db

STATUS_URL = "/model-hub/develops/provider-status/"
API_KEYS_URL = "/model-hub/api-keys/"
GATEWAY_KEY = "gateway-page-saved-key"


@pytest.fixture(autouse=True)
def _no_context():
    clear_workspace_context()
    yield
    clear_workspace_context()


def save_gateway_key(organization, provider, *, workspace=None, base_url=""):
    return AgentccProviderCredential.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        provider_name=provider,
        encrypted_credentials=CredentialManager.encrypt({"api_key": GATEWAY_KEY}),
        base_url=base_url,
    )


def save_settings_key(organization, provider, workspace):
    return ApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        provider=provider,
        key="settings-saved-key",
    )


def status_rows(client):
    response = client.get(STATUS_URL)
    assert response.status_code == 200, response.data
    assert GATEWAY_KEY not in response.content.decode()
    return {row["provider"]: row for row in response.json()["result"]["providers"]}


class TestProviderStatus:
    def test_each_source_is_named_and_has_key_stays_the_settings_key(
        self, auth_client, organization, workspace
    ):
        gateway_row = save_gateway_key(organization, "anthropic")
        save_gateway_key(organization, "groq")
        openai = save_settings_key(organization, "openai", workspace)
        groq = save_settings_key(organization, "groq", workspace)

        rows = status_rows(auth_client)

        def shown(provider):
            row = rows[provider]
            return (
                row["has_key"],
                row["id"],
                row["gateway_connected"],
                row["key_source"],
            )

        assert shown("openai") == (True, str(openai.id), False, "settings")
        assert shown("groq") == (True, str(groq.id), True, "both")
        assert shown("anthropic") == (False, None, True, "gateway")
        assert shown("mistral") == (False, None, False, "none")
        assert rows["anthropic"]["masked_key"] is None
        assert str(gateway_row.id) not in str(rows)

    def test_a_key_of_another_workspace_or_a_turned_off_one_is_not_shown(
        self, auth_client, organization, user
    ):
        other = Workspace.objects.create(
            name="Other", organization=organization, is_active=True, created_by=user
        )
        save_gateway_key(organization, "anthropic", workspace=other)
        row = save_gateway_key(organization, "groq")
        type(row).no_workspace_objects.filter(pk=row.pk).update(is_active=False)

        rows = status_rows(auth_client)

        assert rows["anthropic"]["key_source"] == "none"
        assert rows["groq"]["key_source"] == "none"

    def test_a_gateway_row_that_cannot_be_read_does_not_fail_the_page(
        self, auth_client, organization
    ):
        row = save_gateway_key(organization, "anthropic")
        type(row).no_workspace_objects.filter(pk=row.pk).update(
            encrypted_credentials=b"not-a-token"
        )

        assert status_rows(auth_client)["anthropic"]["gateway_connected"] is False


class TestReadersOfSavedKeys:
    @pytest.mark.parametrize("module", [develop_dataset, dynamic_columns])
    def test_retrieval_columns_fall_back_to_the_gateway_key(
        self, module, organization, workspace
    ):
        view = module.AddVectorDBColumnView()

        def key():
            return view._get_api_key_for_provider(
                organization.id, workspace.id, "openai"
            )

        with pytest.raises(ValueError, match="API key not configured for openai"):
            key()
        row = save_gateway_key(organization, "openai")
        assert key() == GATEWAY_KEY

        # Embeddings are made at the vendor's address: a key for another host
        # is not sent there.
        row.base_url = "https://llm.example.com"
        row.save()
        with pytest.raises(ValueError, match="API key not configured for openai"):
            key()

        save_settings_key(organization, "openai", workspace)
        assert key() == "settings-saved-key"

    def test_embedding_admission_accepts_a_gateway_key(
        self, organization, workspace, user
    ):
        dataset = Dataset.no_workspace_objects.create(
            name="Vectors", organization=organization, workspace=workspace
        )
        authority = {
            "version": 1,
            "actor_id": str(user.pk),
            "organization_id": str(organization.pk),
            "workspace_id": str(workspace.pk),
            "dataset_id": str(dataset.pk),
        }
        config = {"embedding_config": {"type": "openai", "model": "m"}}

        with pytest.raises(PermissionDenied):
            secret_scope.scoped_embedding_key("openai", authority)
        with pytest.raises(PermissionDenied):
            secret_scope._read_vector_references(config, authority)

        save_gateway_key(organization, "openai")

        assert secret_scope.scoped_embedding_key("openai", authority) is None
        secret_scope._read_vector_references(config, authority)

    def test_the_hub_token_falls_back_to_the_gateway_key(self, organization):
        assert organization_hub_token(organization.id) is None
        save_gateway_key(
            organization, "huggingface", base_url="https://router.huggingface.co"
        )
        assert organization_hub_token(organization.id) == GATEWAY_KEY

        save_settings_key(organization, "huggingface", None)
        assert organization_hub_token(organization.id) == "settings-saved-key"

    def test_eval_forms_report_a_gateway_key(self, organization, workspace):
        assert not gateway_provider_connected(organization.id, "openai", workspace.id)
        save_gateway_key(organization, "openai")
        assert gateway_provider_connected(organization.id, "openai", workspace.id)
        # Without a scope: the request's own workspace, or organization-wide.
        assert gateway_provider_connected(organization.id, "openai")
        assert not gateway_provider_connected(None, "openai")


def _ready(organization, workspace):
    return {
        connection["provider"]
        for group in get_decision_catalog(
            organization_id=organization.id, workspace_id=workspace.id
        )
        for connection in group["connections"]
        if connection["is_available"]
    }


def test_decision_judges_are_ready_with_only_a_gateway_key(organization, workspace):
    assert _ready(organization, workspace) == set()
    row = save_gateway_key(organization, "openrouter")
    assert _ready(organization, workspace) == {"openrouter"}

    # A run can't use a key saved for another host, so it is not offered.
    row.base_url = "https://llm.example.com"
    row.save()
    assert _ready(organization, workspace) == set()


class TestXai:
    def test_xai_is_a_provider_a_key_can_be_saved_for(self):
        assert _takes_own_key("xai")
        validate_model_provider_choice("xai")
        assert dict(LiteLlmModelProvider.get_choices())["xai"] == "xAI"

    def test_a_saved_xai_key_shows_in_settings_and_runs_use_it(
        self, auth_client, organization, workspace
    ):
        with (
            patch(
                "model_hub.utils.provider_key_probe.validate_provider_api_key",
                return_value="verified",
            ),
            patch(
                "model_hub.services.gateway_provider_keys.refresh_native_key_discovery",
                return_value=False,
            ),
        ):
            saved = auth_client.post(
                API_KEYS_URL, {"provider": "xai", "key": "xai-own-key"}, format="json"
            )
        assert saved.status_code == 200, saved.data

        row = status_rows(auth_client)["xai"]
        assert (row["display_name"], row["has_key"], row["type"]) == (
            "xAI",
            True,
            "text",
        )
        manager = LiteLLMModelManager(
            "xai/grok-4.7", organization_id=organization.id, workspace_id=workspace.id
        )
        assert manager.get_api_key(organization.id, workspace.id) == "xai-own-key"
        assert manager.credential_provider == "xai"
