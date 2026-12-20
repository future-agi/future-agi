"""Tests for connector OAuth callback initiator verification."""

from unittest.mock import patch

import pytest
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import (
    OrganizationMembership,
    OrganizationRoles,
)
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from ee.falcon_ai.models import MCPConnector
from ee.falcon_ai.views_connectors import bind_oauth_browser, oauth_browser_cookie_name
from tfc.constants.levels import Level


def _create_tenant_and_connector(initiator_role=OrganizationRoles.ADMIN):
    org = Organization.objects.create(name="Connector OAuth Org")
    ws = Workspace.objects.create(name="Connector OAuth WS", organization=org)
    user = User.objects.create_user(
        email="initiator@example.test",
        password="TestPassword123!",
        name="Initiator",
        organization=org,
        role=initiator_role,
    )
    OrganizationMembership.objects.create(
        user=user,
        organization=org,
        role=initiator_role,
        level=Level.ORG_STRING_TO_LEVEL.get(initiator_role, Level.MEMBER),
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=ws,
        role="admin" if initiator_role == OrganizationRoles.ADMIN else "member",
        level=(
            Level.WORKSPACE_ADMIN
            if initiator_role == OrganizationRoles.ADMIN
            else Level.MEMBER
        ),
        is_active=True,
    )
    connector = MCPConnector.objects.create(
        organization=org,
        workspace=ws,
        name="oauth-test-connector",
        server_url="https://mcp.example.com/mcp",
        auth_type="oauth",
        oauth_client_id="client-1",
        oauth_server_metadata={
            "issuer": "https://auth.example.com",
            "authorization_endpoint": "https://auth.example.com/authorize",
            "token_endpoint": "https://auth.example.com/token",
        },
        oauth_code_verifier="verifier-123",
        oauth_state="state-123",
        oauth_initiated_by=user,
        created_by=user,
    )
    return org, ws, user, connector


@pytest.mark.django_db
class TestMCPConnectorOAuthInitiator:
    def test_callback_succeeds_when_initiator_retains_access(self):
        _, _, user, connector = _create_tenant_and_connector()
        client = APIClient()
        client.cookies[oauth_browser_cookie_name()] = bind_oauth_browser(
            connector.id, connector.oauth_state
        )

        with (
            patch(
                "ee.falcon_ai.oauth_client.exchange_code_for_tokens"
            ) as mock_exchange,
            patch(
                "ee.falcon_ai.views_connectors.MCPConnectorProxy.discover_tools_sync",
                return_value={"success": True, "count": 1},
            ),
        ):

            def _mark_verified(conn, code, redirect_uri):
                conn.oauth_state = ""
                conn.oauth_code_verifier = ""
                conn.oauth_initiated_by = None
                conn.is_verified = True
                conn.save(
                    update_fields=[
                        "oauth_state",
                        "oauth_code_verifier",
                        "oauth_initiated_by",
                        "is_verified",
                    ]
                )
                return {"access_token": "tok"}

            mock_exchange.side_effect = _mark_verified
            response = client.get(
                f"/falcon-ai/mcp-connectors/{connector.id}/oauth/callback/",
                {"code": "auth-code", "state": "state-123"},
            )

        assert response.status_code == 200
        mock_exchange.assert_called_once()
        connector.refresh_from_db()
        assert connector.oauth_initiated_by is None
        assert connector.oauth_state == ""

    def test_callback_refused_and_cleared_when_initiator_removed_from_org(self):
        org, _, user, connector = _create_tenant_and_connector()
        OrganizationMembership.objects.filter(user=user, organization=org).update(
            is_active=False
        )
        WorkspaceMembership.no_workspace_objects.filter(user=user).update(
            is_active=False
        )
        client = APIClient()
        client.cookies[oauth_browser_cookie_name()] = bind_oauth_browser(
            connector.id, connector.oauth_state
        )

        with patch(
            "ee.falcon_ai.oauth_client.exchange_code_for_tokens"
        ) as mock_exchange:
            response = client.get(
                f"/falcon-ai/mcp-connectors/{connector.id}/oauth/callback/",
                {"code": "auth-code", "state": "state-123"},
            )

        assert response.status_code == 403
        mock_exchange.assert_not_called()
        connector.refresh_from_db()
        assert connector.oauth_state == ""
        assert connector.oauth_code_verifier == ""
        assert connector.oauth_initiated_by is None

    def test_callback_refused_and_cleared_when_initiator_downgraded(self):
        org, ws, user, connector = _create_tenant_and_connector(
            initiator_role=OrganizationRoles.ADMIN
        )
        # Another user created the connector; initiator was an admin when starting.
        other_creator = User.objects.create_user(
            email="creator@example.test",
            password="TestPassword123!",
            name="Creator",
            organization=org,
        )
        connector.created_by = other_creator
        connector.save(update_fields=["created_by"])

        # Downgrade initiator from org/workspace admin to regular member.
        OrganizationMembership.objects.filter(user=user, organization=org).update(
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
        )
        WorkspaceMembership.no_workspace_objects.filter(user=user, workspace=ws).update(
            role="member",
            level=Level.MEMBER,
        )

        client = APIClient()
        client.cookies[oauth_browser_cookie_name()] = bind_oauth_browser(
            connector.id, connector.oauth_state
        )
        with patch(
            "ee.falcon_ai.oauth_client.exchange_code_for_tokens"
        ) as mock_exchange:
            response = client.get(
                f"/falcon-ai/mcp-connectors/{connector.id}/oauth/callback/",
                {"code": "auth-code", "state": "state-123"},
            )

        assert response.status_code == 403
        mock_exchange.assert_not_called()
        connector.refresh_from_db()
        assert connector.oauth_state == ""
        assert connector.oauth_code_verifier == ""
        assert connector.oauth_initiated_by is None

    def test_authenticate_records_initiating_user(self, auth_client, user, workspace):
        connector = MCPConnector.objects.create(
            organization=user.organization,
            workspace=workspace,
            name="oauth-auth-connector",
            server_url="https://mcp.example.com/mcp",
            auth_type="oauth",
            oauth_client_id="client-1",
            oauth_server_metadata={
                "issuer": "https://auth.example.com",
                "authorization_endpoint": "https://auth.example.com/authorize",
                "token_endpoint": "https://auth.example.com/token",
            },
            created_by=user,
        )

        with patch(
            "ee.falcon_ai.oauth_client.discover_oauth_metadata",
            return_value=connector.oauth_server_metadata,
        ):
            response = auth_client.post(
                f"/falcon-ai/mcp-connectors/{connector.id}/authenticate/",
                {},
                format="json",
            )

        assert response.status_code == 200
        connector.refresh_from_db()
        assert connector.oauth_initiated_by_id == user.id
        assert connector.oauth_state != ""
