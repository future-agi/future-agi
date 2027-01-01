"""A support session reads the MCP configuration and cannot change it."""

from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from mcp_server.models.connection import MCPConnection
from mcp_server.models.oauth_refresh_token import (
    MCPOAuthRefreshFamily,
    MCPOAuthRefreshToken,
)
from mcp_server.models.tool_config import MCPToolGroupConfig
from mcp_server.refresh_tokens import CONNECTION_REVOKED
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = [pytest.mark.django_db, pytest.mark.api]

CONFIG_URL = "/mcp/config/"
TOOL_GROUPS_URL = "/mcp/config/tool-groups/"
GENERATION = 3


def _support_client(user, workspace) -> SignedInClient:
    access = start_sos_session(user, source="test")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


@pytest.fixture
def granted_connection(mcp_connection):
    """An active connection with stored OAuth tokens and a live refresh family."""
    expires_at = timezone.now() + timedelta(hours=1)
    MCPConnection.no_workspace_objects.filter(pk=mcp_connection.pk).update(
        oauth_token_encrypted="stored-access",
        oauth_refresh_token_encrypted="stored-refresh",
        oauth_token_expires_at=expires_at,
        oauth_generation=GENERATION,
    )
    MCPToolGroupConfig.no_workspace_objects.filter(connection=mcp_connection).update(
        enabled_groups=["context", "datasets"], disabled_tools=["list_datasets"]
    )
    family = MCPOAuthRefreshFamily.objects.create(
        connection=mcp_connection, client_id="config-client", scope=["context"]
    )
    MCPOAuthRefreshToken.objects.create(
        family=family, token_hash="a" * 64, expires_at=expires_at
    )
    return mcp_connection


def _stored(connection):
    """Every column of the connection, its tool groups and its refresh grants."""
    pk = connection.pk
    connections = MCPConnection.no_workspace_objects.filter(pk=pk)
    tool_configs = MCPToolGroupConfig.no_workspace_objects.filter(connection_id=pk)
    families = MCPOAuthRefreshFamily.objects.filter(connection_id=pk)
    tokens = MCPOAuthRefreshToken.objects.filter(family__connection_id=pk)
    return {
        "connection": connections.values().get(),
        "tool_config": tool_configs.values().get(),
        "families": list(families.values()),
        "tokens": list(tokens.values()),
    }


def _assert_support_refused(response) -> None:
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    body = response.json()
    assert body["code"] == "support_session"
    assert body["detail"] == RefusesSupportSession.message


@pytest.mark.parametrize(
    ("url", "body"),
    [
        (CONFIG_URL, {"is_active": False}),
        (CONFIG_URL, {"connection_mode": "remote"}),
        (TOOL_GROUPS_URL, {"enabled_groups": ["context", "gateway"]}),
        (TOOL_GROUPS_URL, {"disabled_tools": []}),
    ],
    ids=["disable", "connection-mode", "enabled-groups", "disabled-tools"],
)
def test_support_session_cannot_change_configuration(
    user, workspace, granted_connection, url, body
):
    saved = _stored(granted_connection)

    response = _support_client(user, workspace).put(url, body, format="json")

    _assert_support_refused(response)
    assert _stored(granted_connection) == saved


def test_own_sign_in_disables_connection(user, workspace, granted_connection):
    response = sign_in(user, workspace=workspace).put(
        CONFIG_URL, {"is_active": False}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["is_active"] is False
    stored = _stored(granted_connection)
    connection = stored["connection"]
    assert connection["is_active"] is False
    assert connection["oauth_token_encrypted"] is None
    assert connection["oauth_refresh_token_encrypted"] is None
    assert connection["oauth_generation"] == GENERATION + 1
    (family,) = stored["families"]
    assert family["revoked_at"] is not None
    assert family["revoked_reason"] == CONNECTION_REVOKED


def test_own_sign_in_changes_tool_groups(user, workspace, granted_connection):
    response = sign_in(user, workspace=workspace).put(
        TOOL_GROUPS_URL,
        {"enabled_groups": ["context", "gateway"], "disabled_tools": []},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    tool_config = _stored(granted_connection)["tool_config"]
    assert tool_config["enabled_groups"] == ["context", "gateway"]
    assert tool_config["disabled_tools"] == []


@pytest.mark.parametrize(
    ("url", "body"),
    [
        (CONFIG_URL, {"is_active": "not-a-boolean"}),
        (TOOL_GROUPS_URL, {"enabled_groups": ["invalid_group"]}),
    ],
    ids=["config", "tool-groups"],
)
def test_support_session_is_refused_ahead_of_validation(
    user, workspace, granted_connection, url, body
):
    refused = _support_client(user, workspace).put(url, body, format="json")
    own = sign_in(user, workspace=workspace).put(url, body, format="json")

    _assert_support_refused(refused)
    assert own.status_code == status.HTTP_400_BAD_REQUEST, own.content


@pytest.mark.parametrize(
    ("url", "body"),
    [
        (CONFIG_URL, {"is_active": False}),
        (TOOL_GROUPS_URL, {"enabled_groups": ["context"]}),
    ],
    ids=["config", "tool-groups"],
)
def test_support_session_is_refused_ahead_of_connection_lookup(
    user, workspace, url, body
):
    response = _support_client(user, workspace).put(url, body, format="json")

    _assert_support_refused(response)
    assert not MCPConnection.no_workspace_objects.filter(user=user).exists()


def test_support_session_reads_configuration(user, workspace, granted_connection):
    client = _support_client(user, workspace)
    saved = _stored(granted_connection)

    config = client.get(CONFIG_URL)
    tool_groups = client.get(TOOL_GROUPS_URL)

    assert config.status_code == status.HTTP_200_OK, config.content
    assert config.json()["result"]["id"] == str(granted_connection.pk)
    assert tool_groups.status_code == status.HTTP_200_OK, tool_groups.content
    assert tool_groups.json()["result"]["enabled_groups"] == ["context", "datasets"]
    assert _stored(granted_connection) == saved
