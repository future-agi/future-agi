"""Tests for Get Started provider key completion (including AI Gateway OpenRouter) and PaLM exclusion."""

from __future__ import annotations

import pytest
from rest_framework import status

from agentcc.models.provider_credential import AgentccProviderCredential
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
        provider="openrouter",
        credential_type="api_key",
        encrypted_value="enc:v1:stub-openrouter-value",
        is_active=True,
        deleted=False,
    )

    after = auth_client.get("/accounts/first-checks/")
    assert after.status_code == status.HTTP_200_OK
    assert after.json()["result"]["keys"] is True


@pytest.mark.django_db
def test_provider_status_excludes_deprecated_palm_unless_already_saved(auth_client):
    """GetProviderStatusView omits deprecated PaLM when the organization has no legacy PaLM key."""
    resp = auth_client.get("/model-hub/develops/provider-status/")
    assert resp.status_code == status.HTTP_200_OK
    providers = resp.json()["result"]["providers"]
    provider_ids = {p["provider"] for p in providers}
    assert LiteLlmModelProvider.PALM.value not in provider_ids
    assert LiteLlmModelProvider.OPENROUTER.value in provider_ids
