"""Tests for Get Started provider key completion (including AI Gateway OpenRouter) and PaLM exclusion."""

from __future__ import annotations

import pytest
from rest_framework import status

from accounts.models import User
from accounts.models.workspace import Workspace
from agentcc.models.provider_credential import AgentccProviderCredential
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
        encrypted_credentials=b"enc:v1:stub-openrouter-value",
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
def test_first_checks_non_default_workspace_sees_org_key_and_isolates_sibling_workspace(
    auth_client, user, organization
):
    """A non-default workspace ignores sibling workspace keys but honors org-level keys."""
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
    AgentccProviderCredential.no_workspace_objects.create(
        organization=organization,
        workspace=ws_b,
        provider_name="openrouter",
        encrypted_credentials=b"enc:v1:stub-ws-b-only",
        is_active=True,
        deleted=False,
    )

    auth_client.set_workspace(ws_a)
    ws_a_before = auth_client.get("/accounts/first-checks/")
    assert ws_a_before.status_code == status.HTTP_200_OK
    assert ws_a_before.json()["result"]["keys"] is False

    org_key = ApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=None,
        provider=LiteLlmModelProvider.ANTHROPIC.value,
        key="synthetic-org-level-fallback-key",
        user=None,
    )
    ApiKey.no_workspace_objects.filter(pk=org_key.pk).update(workspace=None)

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
