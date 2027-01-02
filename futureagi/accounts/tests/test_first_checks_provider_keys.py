"""Tests for Get Started provider key completion (including AI Gateway OpenRouter) and PaLM exclusion."""

from __future__ import annotations

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models import User
from accounts.models.workspace import Workspace
from agentcc.models.provider_credential import AgentccProviderCredential
from integrations.services.credentials import CredentialManager
from model_hub.models.api_key import ApiKey
from model_hub.models.choices import LiteLlmModelProvider


@pytest.mark.django_db
def test_first_checks_marks_keys_complete_when_openrouter_gateway_credential_exists(
    auth_client, organization
):
    """Saving an active AI Gateway provider credential (e.g. OpenRouter) completes the Add keys step."""
    before = auth_client.get("/accounts/first-checks/")
    assert before.status_code == status.HTTP_200_OK
    assert before.json()["result"]["keys"] is False

    AgentccProviderCredential.no_workspace_objects.create(
        organization=organization,
        provider_name="openrouter",
        encrypted_credentials=CredentialManager.encrypt(
            {"api_key": "synthetic-openrouter-key"}
        ),
        is_active=True,
        deleted=False,
    )

    after = auth_client.get("/accounts/first-checks/")
    assert after.status_code == status.HTTP_200_OK
    assert after.json()["result"]["keys"] is True


@pytest.mark.django_db
@pytest.mark.parametrize("saved_by_other_user", [False, True])
def test_first_checks_marks_keys_complete_for_org_or_teammate_provider_api_key(
    auth_client, organization, workspace, saved_by_other_user
):
    """Any active provider ApiKey visible in the workspace completes the Add keys step."""
    before = auth_client.get("/accounts/first-checks/")
    assert before.status_code == status.HTTP_200_OK
    assert before.json()["result"]["keys"] is False

    key_owner = None
    if saved_by_other_user:
        key_owner = User.objects.create_user(
            email="teammate-key-owner@futureagi.com",
            password="testpassword123",
            name="Teammate Key Owner",
            organization=organization,
        )

    ApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        provider=LiteLlmModelProvider.OPENAI.value,
        key="synthetic-org-visible-key",
        user=key_owner,
    )

    after = auth_client.get("/accounts/first-checks/")
    assert after.status_code == status.HTTP_200_OK
    assert after.json()["result"]["keys"] is True


@pytest.mark.django_db
def test_first_checks_ignores_rejected_empty_or_metadata_only_provider_api_keys(
    auth_client, user, organization, workspace
):
    """Rejected, empty, or metadata-only ApiKey rows must not mark keys done."""
    ApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        provider=LiteLlmModelProvider.OPENAI.value,
        key="synthetic-rejected-key",
        user=user,
        auth_failed_at=timezone.now(),
        auth_error_class="AuthenticationError",
    )
    ApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        provider=LiteLlmModelProvider.ANTHROPIC.value,
        key="",
        config_json={},
        user=user,
    )
    ApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        provider=LiteLlmModelProvider.COHERE.value,
        key="   ",
        user=user,
    )
    ApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        provider=LiteLlmModelProvider.BEDROCK.value,
        key=None,
        config_json={"aws_region_name": "us-east-1"},
        user=user,
    )
    ApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        provider=LiteLlmModelProvider.AZURE.value,
        key="synthetic-plain-azure-key",
        config_json={
            "api_key": "synthetic-azure-key",
            "api_base": "https://example.openai.azure.com",
        },
        user=user,
    )

    resp = auth_client.get("/accounts/first-checks/")
    assert resp.status_code == status.HTTP_200_OK
    assert resp.json()["result"]["keys"] is False


@pytest.mark.django_db
def test_first_checks_rejected_workspace_key_shadows_valid_org_key(
    auth_client, user, organization, workspace
):
    """A rejected workspace key for a provider must not be bypassed by a valid org key."""
    org_key = ApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=None,
        provider=LiteLlmModelProvider.OPENAI.value,
        key="synthetic-valid-org-openai-key",
        user=None,
    )
    ApiKey.no_workspace_objects.filter(pk=org_key.pk).update(workspace=None)

    ApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        provider=LiteLlmModelProvider.OPENAI.value,
        key="synthetic-rejected-ws-openai-key",
        user=user,
        auth_failed_at=timezone.now(),
        auth_error_class="AuthenticationError",
    )

    resp = auth_client.get("/accounts/first-checks/")
    assert resp.status_code == status.HTTP_200_OK
    assert resp.json()["result"]["keys"] is False


@pytest.mark.django_db
def test_first_checks_rejected_settings_key_shadows_valid_gateway_key(
    auth_client, user, organization, workspace
):
    """A rejected Settings ApiKey shadows a valid Gateway credential for that provider."""
    ApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        provider=LiteLlmModelProvider.OPENAI.value,
        key="synthetic-rejected-settings-openai",
        user=user,
        auth_failed_at=timezone.now(),
        auth_error_class="AuthenticationError",
    )
    AgentccProviderCredential.no_workspace_objects.create(
        organization=organization,
        workspace=None,
        provider_name="openai",
        encrypted_credentials=CredentialManager.encrypt(
            {"api_key": "synthetic-valid-gateway-openai"}
        ),
        is_active=True,
        deleted=False,
    )

    resp = auth_client.get("/accounts/first-checks/")
    assert resp.status_code == status.HTTP_200_OK
    assert resp.json()["result"]["keys"] is False


@pytest.mark.django_db
def test_first_checks_non_default_ws_org_settings_key_shadows_gateway_key(
    auth_client, user, organization
):
    """In a non-default workspace, an invalid org-level Settings key still shadows Gateway."""
    ws_non_default = Workspace.objects.create(
        name="Non-Default Shadow Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    org_key = ApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=None,
        provider=LiteLlmModelProvider.OPENAI.value,
        key="synthetic-rejected-org-openai",
        user=None,
        auth_failed_at=timezone.now(),
        auth_error_class="AuthenticationError",
    )
    ApiKey.no_workspace_objects.filter(pk=org_key.pk).update(workspace=None)
    AgentccProviderCredential.no_workspace_objects.create(
        organization=organization,
        workspace=None,
        provider_name="openai",
        encrypted_credentials=CredentialManager.encrypt(
            {"api_key": "synthetic-valid-org-gateway-openai"}
        ),
        is_active=True,
        deleted=False,
    )

    auth_client.set_workspace(ws_non_default)
    resp = auth_client.get("/accounts/first-checks/")
    assert resp.status_code == status.HTTP_200_OK
    assert resp.json()["result"]["keys"] is False


@pytest.mark.django_db
def test_first_checks_ignores_unusable_corrupt_or_rejected_gateway_credentials(
    auth_client, organization
):
    """Empty, corrupt, metadata-only, or rejected gateway credentials do not mark keys done."""
    AgentccProviderCredential.no_workspace_objects.create(
        organization=organization,
        provider_name="openai",
        encrypted_credentials=CredentialManager.encrypt(
            {"api_key": "synthetic-gw-key"}
        ),
        extra_config={"auth_rejected": True},
        is_active=True,
        deleted=False,
    )
    AgentccProviderCredential.no_workspace_objects.create(
        organization=organization,
        provider_name="anthropic",
        encrypted_credentials=CredentialManager.encrypt({"api_key": ""}),
        is_active=True,
        deleted=False,
    )
    AgentccProviderCredential.no_workspace_objects.create(
        organization=organization,
        provider_name="openrouter",
        encrypted_credentials=b"enc:v1:corrupt-unencrypted-stub",
        is_active=True,
        deleted=False,
    )
    AgentccProviderCredential.no_workspace_objects.create(
        organization=organization,
        provider_name="cohere",
        encrypted_credentials=b"not-a-token",
        is_active=True,
        deleted=False,
    )
    AgentccProviderCredential.no_workspace_objects.create(
        organization=organization,
        provider_name="groq",
        encrypted_credentials=b"",
        is_active=True,
        deleted=False,
    )
    AgentccProviderCredential.no_workspace_objects.create(
        organization=organization,
        provider_name="bedrock",
        encrypted_credentials=CredentialManager.encrypt({"aws_region": "us-east-1"}),
        is_active=True,
        deleted=False,
    )
    AgentccProviderCredential.no_workspace_objects.create(
        organization=organization,
        provider_name="aws_bedrock",
        encrypted_credentials=CredentialManager.encrypt(
            {"aws_access_key_id": 12345, "aws_secret_access_key": ["bad"]}
        ),
        is_active=True,
        deleted=False,
    )

    resp = auth_client.get("/accounts/first-checks/")
    assert resp.status_code == status.HTTP_200_OK
    assert resp.json()["result"]["keys"] is False


@pytest.mark.django_db
def test_first_checks_workspace_scoping_matches_provider_status(
    auth_client, user, organization
):
    """Non-default workspaces isolate sibling and null-workspace ApiKeys, while honoring their own keys and org gateway keys."""
    ws_a = Workspace.objects.create(
        name="Workspace A",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    ws_b = Workspace.objects.create(
        name="Workspace B",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )

    ApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=ws_b,
        provider=LiteLlmModelProvider.OPENAI.value,
        key="synthetic-ws-b-only-key",
        user=user,
    )
    org_key = ApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=None,
        provider=LiteLlmModelProvider.ANTHROPIC.value,
        key="synthetic-org-null-workspace-key",
        user=None,
    )
    ApiKey.no_workspace_objects.filter(pk=org_key.pk).update(workspace=None)
    AgentccProviderCredential.no_workspace_objects.create(
        organization=organization,
        workspace=ws_b,
        provider_name="openrouter",
        encrypted_credentials=CredentialManager.encrypt(
            {"api_key": "synthetic-ws-b-gw"}
        ),
        is_active=True,
        deleted=False,
    )

    # Default workspace sees the org-level (workspace=None) ApiKey, matching GetProviderStatusView.
    default_resp = auth_client.get("/accounts/first-checks/")
    assert default_resp.status_code == status.HTTP_200_OK
    assert default_resp.json()["result"]["keys"] is True

    # Non-default ws_a sees neither ws_b's keys nor the null-workspace ApiKey (matches GetProviderStatusView).
    auth_client.set_workspace(ws_a)
    ws_a_before = auth_client.get("/accounts/first-checks/")
    assert ws_a_before.status_code == status.HTTP_200_OK
    assert ws_a_before.json()["result"]["keys"] is False

    # An org-level gateway credential (workspace=None) is visible in non-default workspaces.
    org_gw = AgentccProviderCredential.no_workspace_objects.create(
        organization=organization,
        workspace=None,
        provider_name="groq",
        encrypted_credentials=CredentialManager.encrypt(
            {"api_key": "synthetic-org-gw"}
        ),
        is_active=True,
        deleted=False,
    )
    ws_a_org_gw = auth_client.get("/accounts/first-checks/")
    assert ws_a_org_gw.status_code == status.HTTP_200_OK
    assert ws_a_org_gw.json()["result"]["keys"] is True

    # Removing the org-level gateway credential returns ws_a to False until ws_a saves its own ApiKey.
    AgentccProviderCredential.no_workspace_objects.filter(pk=org_gw.pk).update(
        is_active=False
    )
    ws_a_after_gw_disabled = auth_client.get("/accounts/first-checks/")
    assert ws_a_after_gw_disabled.status_code == status.HTTP_200_OK
    assert ws_a_after_gw_disabled.json()["result"]["keys"] is False

    # Saving a valid key inside ws_a marks keys complete for ws_a.
    ApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=ws_a,
        provider=LiteLlmModelProvider.OPENAI.value,
        key="synthetic-ws-a-key",
        user=None,
    )
    ws_a_after = auth_client.get("/accounts/first-checks/")
    assert ws_a_after.status_code == status.HTTP_200_OK
    assert ws_a_after.json()["result"]["keys"] is True


@pytest.mark.django_db
def test_provider_status_excludes_deprecated_palm_unless_already_saved(auth_client):
    """GetProviderStatusView omits deprecated PaLM when the organization has no legacy PaLM key."""
    resp = auth_client.get("/model-hub/develops/provider-status/")
    assert resp.status_code == status.HTTP_200_OK
    providers = resp.json()["result"]["providers"]
    provider_ids = {p["provider"] for p in providers}
    assert LiteLlmModelProvider.PALM.value not in provider_ids
    assert LiteLlmModelProvider.OPENROUTER.value in provider_ids
