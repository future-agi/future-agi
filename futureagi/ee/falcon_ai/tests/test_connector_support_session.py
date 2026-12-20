"""Support sessions may list/read Falcon MCP connectors, never change or auth them."""

import socket
from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from ee.falcon_ai import outbound
from ee.falcon_ai.mcp_proxy import MCPConnectorProxy
from ee.falcon_ai.models import MCPConnector
from tfc.tests.sign_in import SignedInClient, sign_in
from tfc.utils import ssrf_guard

pytestmark = [pytest.mark.django_db, pytest.mark.api]

LIST_URL = "/falcon-ai/mcp-connectors/"
SERVER_URL = "https://mcp.example.com/mcp"
PUBLIC_IP = "93.184.216.34"


@pytest.fixture
def public_dns(monkeypatch):
    monkeypatch.delenv(outbound.ALLOW_PRIVATE_ENV, raising=False)

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if host != "mcp.example.com":
            raise socket.gaierror(socket.EAI_NONAME, "not known")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, port or 0))]

    monkeypatch.setattr(ssrf_guard.socket, "getaddrinfo", fake_getaddrinfo)


def _support_client(user, workspace) -> SignedInClient:
    access = start_sos_session(user, source="test")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _assert_support_refused(response) -> None:
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    body = response.json()
    assert body["code"] == "support_session"
    assert body["detail"] == RefusesSupportSession.message


def _make_connector(user, workspace, **overrides):
    fields = {
        "organization": user.organization,
        "workspace": workspace,
        "name": "Docs Connector",
        "server_url": SERVER_URL,
        "auth_type": "oauth",
        "discovered_tools": [{"name": "search_docs"}],
        "created_by": user,
    }
    fields.update(overrides)
    return MCPConnector.objects.create(**fields)


class TestMCPConnectorSupportSession:
    def test_support_session_reads_connectors(self, user, workspace):
        connector = _make_connector(user, workspace)
        support = _support_client(user, workspace)

        list_resp = support.get(LIST_URL)
        detail_resp = support.get(f"{LIST_URL}{connector.id}/")

        assert list_resp.status_code == status.HTTP_200_OK, list_resp.content
        assert detail_resp.status_code == status.HTTP_200_OK, detail_resp.content

    def test_support_session_cannot_create_connector(self, user, workspace, public_dns):
        body = {"name": "New Connector", "server_url": SERVER_URL}

        refused = _support_client(user, workspace).post(LIST_URL, body, format="json")
        _assert_support_refused(refused)
        assert not MCPConnector.objects.filter(name="New Connector").exists()

        allowed = sign_in(user, workspace=workspace).post(LIST_URL, body, format="json")
        assert allowed.status_code == status.HTTP_201_CREATED, allowed.content
        assert MCPConnector.objects.filter(name="New Connector").exists()

    def test_support_session_cannot_update_or_delete_connector(self, user, workspace):
        connector = _make_connector(user, workspace)
        path = f"{LIST_URL}{connector.id}/"
        support = _support_client(user, workspace)
        own = sign_in(user, workspace=workspace)

        _assert_support_refused(support.patch(path, {"name": "Renamed"}, format="json"))
        connector.refresh_from_db()
        assert connector.name == "Docs Connector"

        updated = own.patch(path, {"name": "Renamed"}, format="json")
        assert updated.status_code == status.HTTP_200_OK, updated.content
        connector.refresh_from_db()
        assert connector.name == "Renamed"

        _assert_support_refused(support.delete(path))
        connector.refresh_from_db()
        assert connector.deleted is False

        deleted = own.delete(path)
        assert deleted.status_code == status.HTTP_204_NO_CONTENT, deleted.content
        connector.refresh_from_db()
        assert connector.deleted is True

    def test_support_session_cannot_authenticate_connector(self, user, workspace):
        connector = _make_connector(user, workspace, auth_type="oauth")
        path = f"{LIST_URL}{connector.id}/authenticate/"

        with patch(
            "ee.falcon_ai.oauth_client.build_authorization_url",
            return_value="https://auth.example.com/authorize?state=s",
        ) as mock_auth_url:
            refused = _support_client(user, workspace).post(path, {}, format="json")
            _assert_support_refused(refused)
            mock_auth_url.assert_not_called()

            allowed = sign_in(user, workspace=workspace).post(path, {}, format="json")
            assert allowed.status_code == status.HTTP_200_OK, allowed.content
            mock_auth_url.assert_called_once()

    def test_support_session_cannot_discover_test_or_toggle_tools(
        self, user, workspace
    ):
        connector = _make_connector(user, workspace, auth_type="api_key")
        support = _support_client(user, workspace)
        own = sign_in(user, workspace=workspace)

        with patch.object(
            MCPConnectorProxy,
            "discover_tools_sync",
            return_value={"success": True, "count": 1},
        ) as mock_discover:
            _assert_support_refused(
                support.post(f"{LIST_URL}{connector.id}/discover/", {}, format="json")
            )
            mock_discover.assert_not_called()

            discovered = own.post(
                f"{LIST_URL}{connector.id}/discover/", {}, format="json"
            )
            assert discovered.status_code == status.HTTP_200_OK, discovered.content
            mock_discover.assert_called_once()

        with patch.object(
            MCPConnectorProxy,
            "test_connection_sync",
            return_value={"success": True, "latency_ms": 5},
        ) as mock_test:
            _assert_support_refused(
                support.post(f"{LIST_URL}{connector.id}/test/", {}, format="json")
            )
            mock_test.assert_not_called()

            tested = own.post(f"{LIST_URL}{connector.id}/test/", {}, format="json")
            assert tested.status_code == status.HTTP_200_OK, tested.content
            mock_test.assert_called_once()

        tools_path = f"{LIST_URL}{connector.id}/tools/"
        body = {"enabled_tool_names": ["search_docs"]}
        _assert_support_refused(support.patch(tools_path, body, format="json"))
        connector.refresh_from_db()
        assert connector.enabled_tool_names == []

        toggled = own.patch(tools_path, body, format="json")
        assert toggled.status_code == status.HTTP_200_OK, toggled.content
        connector.refresh_from_db()
        assert connector.enabled_tool_names == ["search_docs"]
