"""Regression tests for MCPConnection (user, workspace) constraint conflicts and consent workspace requirement."""

from __future__ import annotations

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import Organization
from mcp_server.models.connection import MCPConnection
from mcp_server.models.oauth_client import MCPOAuthClient
from mcp_server.models.oauth_code import MCPOAuthCode
from mcp_server.oauth_revocation import ensure_active_grant_connection
from mcp_server.oauth_utils import hash_client_secret
from mcp_server.usage_helpers import (
    MCPConnectionOrganizationConflictError,
    get_or_create_connection,
)


@pytest.mark.django_db
def test_get_or_create_connection_raises_conflict_instead_of_integrity_error(
    user, organization, workspace
):
    other_org = Organization.objects.create(name="Conflicting MCP Org")
    MCPConnection.no_workspace_objects.create(
        user=user,
        organization=other_org,
        workspace=workspace,
        is_active=True,
    )

    with pytest.raises(MCPConnectionOrganizationConflictError):
        get_or_create_connection(user, organization, workspace)


@pytest.mark.django_db
def test_ensure_active_grant_connection_returns_none_on_conflicting_org_row(
    user, organization, workspace
):
    other_org = Organization.objects.create(name="Conflicting Grant Org")
    MCPConnection.no_workspace_objects.create(
        user=user,
        organization=other_org,
        workspace=workspace,
        is_active=True,
    )

    assert (
        ensure_active_grant_connection(
            user,
            organization,
            workspace,
            issued_at=timezone.now(),
        )
        is None
    )


@pytest.mark.django_db
def test_legacy_code_exchange_returns_400_on_conflicting_user_workspace_connection(
    user, organization, workspace
):
    from django.core.cache import cache

    from mcp_server.views.oauth import LEGACY_CODE_SESSION_PREFIX

    other_org = Organization.objects.create(name="Conflicting Exchange Org")
    MCPConnection.no_workspace_objects.create(
        user=user,
        organization=other_org,
        workspace=workspace,
        is_active=True,
    )

    secret = "conflict-client-secret"
    redirect_uri = "https://client.example.com/callback"
    client_obj = MCPOAuthClient.objects.create(
        client_id="conflict-test-client",
        client_secret_hash=hash_client_secret(secret),
        name="Conflict Test Client",
        redirect_uris=[redirect_uri],
    )
    code_value = "conflict-code-12345"
    MCPOAuthCode.objects.create(
        code=code_value,
        client=client_obj,
        user=user,
        organization=organization,
        workspace=workspace,
        redirect_uri=redirect_uri,
        scope=["context"],
    )
    cache.set(
        f"{LEGACY_CODE_SESSION_PREFIX}{code_value}",
        user.get_session_auth_hash(),
        timeout=300,
    )

    api_client = APIClient()
    response = api_client.post(
        "/mcp/oauth/token/",
        data={
            "grant_type": "authorization_code",
            "code": code_value,
            "client_id": client_obj.client_id,
            "client_secret": secret,
            "redirect_uri": redirect_uri,
        },
        format="json",
    )

    assert response.status_code == 400
    assert response.json().get("error") == "invalid_grant"
