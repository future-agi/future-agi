"""Results from a connector's previous server are not saved over an edit that
pointed it at another server meanwhile.

Refreshing a token, starting or finishing an OAuth sign-in and discovering
tools each call the connector's server and then save what came back. If the
connector was pointed at another server during that call (the edit clears
its credentials and tools), the save is skipped, the call fails cleanly, and
the stored row keeps the cleared values. With no such edit, each still saves
as before.

Also here: a sign-in finishes only for the state it started with; an edit
compares against the row as stored now; a different authorization server
means a new registration; listing without a workspace follows the same rule
as reading one connector; an old workspace-admin role name stored on an
organization membership grants nothing there; the admin form leaves the
credentials and verification out and refuses a page loaded before another
edit, the app's own saves included; a refresh is not saved over a newer
sign-in, and a call whose refresh loses sends nothing; and a connector holding
a credential is called at its configured URL only.

Servers, tokens and codes here are synthetic; the network is replaced by a
mock transport, and the edit is made from inside it, mid-call.
"""

import json
import socket
import uuid
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from asgiref.sync import async_to_sync
from channels.db import database_sync_to_async
from django.contrib import admin as django_admin
from django.contrib.admin.models import LogEntry
from django.contrib.messages import get_messages
from django.test import Client, RequestFactory
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from agentcc.services.credential_manager import decrypt_token, encrypt_token
from conftest import WorkspaceAwareAPIClient
from ee.falcon_ai import oauth_client, outbound, views_connectors
from ee.falcon_ai.admin import MCPConnectorAdmin
from ee.falcon_ai.credentials import AUTH_REQUIRED, FalconCredentialError
from ee.falcon_ai.mcp_proxy import MCPConnectorProxy
from ee.falcon_ai.models import MCPConnector
from ee.falcon_ai.views_connectors import MCPConnectorListView
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.utils import ssrf_guard

LIST_URL = "/falcon-ai/mcp-connectors/"
PUBLIC_IP = "93.184.216.34"
OLD_SERVER_URL = "https://mcp.example.com/mcp"
NEW_SERVER_URL = "https://mcp.example.net/mcp"
METADATA_URL = "https://mcp.example.com/.well-known/oauth-authorization-server"
REGISTER_URL = "https://auth.example.com/register"
TOKEN_URL = "https://auth.example.com/token"
METADATA = {
    "issuer": "https://auth.example.com",
    "authorization_endpoint": "https://auth.example.com/authorize",
    "token_endpoint": TOKEN_URL,
    "registration_endpoint": REGISTER_URL,
}
OLD_CLIENT_ID = "synthetic-registered-client"
OLD_CLIENT_SECRET = "synthetic-registered-secret"
NEW_ACCESS = "synthetic-new-access"
NEW_REFRESH = "synthetic-new-refresh"
SERVER_TOOL = "synthetic_server_tool"
STATE = "synthetic-state"
NEWER_STATE = "synthetic-newer-state"
NEWER_ACCESS = "synthetic-newer-access"
NEWER_REFRESH = "synthetic-newer-refresh"
CREDENTIAL_FORM_FIELDS = (
    "auth_header_value",
    "oauth_access_token",
    "oauth_refresh_token",
    "oauth_token_expires_at",
    "oauth_client_id",
    "oauth_client_secret",
    "oauth_server_metadata",
    "oauth_code_verifier",
    "oauth_state",
)


def _repoint(connector):
    """Points the stored row at the new server the way an edit does, leaving
    ``connector`` (the copy in use) as it was."""
    row = MCPConnector.no_workspace_objects.get(pk=connector.pk)
    row.server_url = NEW_SERVER_URL
    fields = ["server_url", *row.clear_credentials(), *row.reset_verification()]
    row.save(update_fields=[*fields, "updated_at"])


def _repoint_with_header(connector):
    """Like ``_repoint``, with a new header value sent in the same edit."""
    row = MCPConnector.no_workspace_objects.get(pk=connector.pk)
    row.server_url = NEW_SERVER_URL
    row.auth_header_value = encrypt_token("synthetic-new-header")
    cleared = row.clear_credentials(keep_header_value=True)
    fields = ["server_url", "auth_header_value", *cleared]
    fields += row.reset_verification()
    row.save(update_fields=[*fields, "updated_at"])


def _start_newer_sign_in(connector):
    """Replaces the pending sign-in's state, as a second authenticate does."""
    MCPConnector.no_workspace_objects.filter(pk=connector.pk).update(
        oauth_state=NEWER_STATE,
        oauth_code_verifier="synthetic-newer-verifier",
    )


@pytest.fixture
def old_server(monkeypatch):
    """Answers for the previous server and its authorization server in place
    of the network. When ``repoint_on`` is requested, ``connector`` is first
    pointed at the new server, as an edit made during the call would (or
    ``edit`` is run on it instead). ``status`` is what the previous server
    itself answers with."""
    state = SimpleNamespace(
        connector=None, repoint_on=None, edit=_repoint, requests=[], status=200
    )

    def handler(request):
        url = str(request.url)
        state.requests.append((url, request.headers.get("authorization")))
        if state.repoint_on == url and state.connector is not None:
            state.edit(state.connector)
            state.repoint_on = None
        if url == METADATA_URL:
            return httpx.Response(200, json=METADATA)
        if url == REGISTER_URL:
            return httpx.Response(
                201,
                json={"client_id": OLD_CLIENT_ID, "client_secret": OLD_CLIENT_SECRET},
            )
        if url == TOKEN_URL:
            return httpx.Response(
                200,
                json={
                    "access_token": NEW_ACCESS,
                    "refresh_token": NEW_REFRESH,
                    "expires_in": 3600,
                },
            )
        if url == OLD_SERVER_URL and state.status != 200:
            return httpx.Response(state.status)
        if url == OLD_SERVER_URL:
            # An answer carries the id of the request it answers.
            body = json.loads(request.content or b"{}")
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body.get("id"),
                    "result": {"tools": [{"name": SERVER_TOOL}]},
                },
            )
        return httpx.Response(404)

    def mock_client(timeout, **kwargs):
        return httpx.Client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(
        outbound,
        "redirecting_client",
        lambda timeout: mock_client(timeout, follow_redirects=True),
    )
    monkeypatch.setattr(outbound, "client", lambda timeout: mock_client(timeout))
    return state


@pytest.fixture
def dns(monkeypatch):
    table = {"mcp.example.com": [PUBLIC_IP], "mcp.example.net": [PUBLIC_IP]}
    original = ssrf_guard.socket.getaddrinfo

    def getaddrinfo(host, port, *args, **kwargs):
        if host not in table:
            return original(host, port, *args, **kwargs)
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 0))
            for ip in table[host]
        ]

    monkeypatch.setattr(ssrf_guard.socket, "getaddrinfo", getaddrinfo)
    monkeypatch.delenv(outbound.ALLOW_PRIVATE_ENV, raising=False)
    return table


def _connector(user, workspace, **overrides):
    fields = {
        "organization": workspace.organization,
        "workspace": workspace,
        "name": "Synthetic connector",
        "server_url": OLD_SERVER_URL,
        "transport": "streamable_http",
        "auth_type": "oauth",
        "oauth_server_metadata": METADATA,
        "oauth_client_id": "synthetic-client",
        "oauth_client_secret": oauth_client._encode_token("synthetic-secret"),
        "oauth_access_token": oauth_client._encode_token("synthetic-access"),
        "oauth_refresh_token": oauth_client._encode_token("synthetic-refresh"),
        "oauth_token_expires_at": timezone.now() + timedelta(hours=1),
        "created_by": user,
    }
    fields.update(overrides)
    return MCPConnector.objects.create(**fields)


def _row(connector):
    return MCPConnector.no_workspace_objects.get(pk=connector.pk)


def _assert_row_keeps_the_repoint(connector):
    row = _row(connector)
    assert row.server_url == NEW_SERVER_URL
    assert row.oauth_access_token == ""
    assert row.oauth_refresh_token == ""
    assert row.oauth_token_expires_at is None
    assert row.oauth_client_id == ""
    assert row.oauth_client_secret == ""
    assert row.oauth_server_metadata == {}
    assert row.oauth_code_verifier == ""
    assert row.oauth_state == ""
    assert row.discovered_tools == []
    assert row.enabled_tool_names == []
    assert row.is_verified is False


def _decoded(value):
    return oauth_client._decode_token(value)


@pytest.mark.django_db
class TestTokenRefresh:
    def test_a_refresh_answered_after_a_repoint_is_not_saved(
        self, user, workspace, old_server
    ):
        connector = _connector(user, workspace)
        old_server.connector, old_server.repoint_on = connector, TOKEN_URL

        with pytest.raises(FalconCredentialError):
            oauth_client.refresh_access_token(connector)

        _assert_row_keeps_the_repoint(connector)
        # The copy in use carries nothing returned by the old server either.
        assert _decoded(connector.oauth_access_token) != NEW_ACCESS
        assert _decoded(connector.oauth_refresh_token) != NEW_REFRESH

    def test_a_refresh_with_no_repoint_is_saved(self, user, workspace, old_server):
        connector = _connector(user, workspace)

        oauth_client.refresh_access_token(connector)

        row = _row(connector)
        assert row.server_url == OLD_SERVER_URL
        assert _decoded(row.oauth_access_token) == NEW_ACCESS
        assert _decoded(row.oauth_refresh_token) == NEW_REFRESH
        assert row.oauth_token_expires_at is not None

    def test_a_token_refreshed_across_a_repoint_is_never_sent(
        self, user, workspace, old_server
    ):
        connector = _connector(
            user,
            workspace,
            oauth_token_expires_at=timezone.now() - timedelta(minutes=5),
        )
        old_server.connector, old_server.repoint_on = connector, TOKEN_URL

        result = MCPConnectorProxy().discover_tools_sync(connector)

        assert result == {
            "success": False,
            "error": AUTH_REQUIRED,
            "code": AUTH_REQUIRED,
        }
        # Nothing at all goes to the server: not the old token, and not a
        # request without one either.
        sent = [auth for url, auth in old_server.requests if url == OLD_SERVER_URL]
        assert sent == []
        _assert_row_keeps_the_repoint(connector)


def _new_authorization_server(connector):
    """Points the same connector at a new authorization server, as a
    rediscovery that finds another issuer does: new metadata, registration
    and tokens cleared."""
    MCPConnector.no_workspace_objects.filter(pk=connector.pk).update(
        oauth_server_metadata={**METADATA, "issuer": "https://other-auth.example.test"},
        oauth_client_id="",
        oauth_client_secret="",
        oauth_access_token="",
        oauth_refresh_token="",
        oauth_token_expires_at=None,
    )


def _repoint_and_back(connector):
    """Points the connector at the new server and back again: the URL ends as
    it was, with the credentials cleared on the way."""
    _repoint(connector)
    row = MCPConnector.no_workspace_objects.get(pk=connector.pk)
    row.server_url = OLD_SERVER_URL
    fields = ["server_url", *row.clear_credentials(), *row.reset_verification()]
    row.save(update_fields=[*fields, "updated_at"])


def _newer_sign_in_same_registration(connector):
    """Stores the tokens of a newer sign-in at the same server, with the same
    client registration and metadata: only the tokens differ."""
    MCPConnector.no_workspace_objects.filter(pk=connector.pk).update(
        oauth_access_token=oauth_client._encode_token(NEWER_ACCESS),
        oauth_refresh_token=oauth_client._encode_token(NEWER_REFRESH),
        oauth_token_expires_at=timezone.now() + timedelta(hours=1),
        updated_at=timezone.now(),
    )


def _new_metadata_only(connector):
    """Stores new metadata for the same authorization server; the client
    registration and tokens stay as they were."""
    MCPConnector.no_workspace_objects.filter(pk=connector.pk).update(
        oauth_server_metadata={
            **METADATA,
            "authorization_endpoint": "https://auth.example.com/authorize-v2",
        },
    )


@pytest.mark.django_db
class TestRefreshBoundToItsSignIn:
    def test_a_refresh_answered_after_a_newer_sign_in_is_not_saved(
        self, user, workspace, old_server
    ):
        connector = _connector(user, workspace)
        old_server.connector, old_server.repoint_on = connector, TOKEN_URL
        old_server.edit = _newer_sign_in_same_registration

        with pytest.raises(FalconCredentialError):
            oauth_client.refresh_access_token(connector)

        row = _row(connector)
        assert row.server_url == OLD_SERVER_URL
        assert row.oauth_client_id == "synthetic-client"
        assert _decoded(row.oauth_access_token) == NEWER_ACCESS
        assert _decoded(row.oauth_refresh_token) == NEWER_REFRESH

    def test_a_refresh_answered_after_new_metadata_alone_is_not_saved(
        self, user, workspace, old_server
    ):
        connector = _connector(user, workspace)
        old_server.connector, old_server.repoint_on = connector, TOKEN_URL
        old_server.edit = _new_metadata_only

        with pytest.raises(FalconCredentialError):
            oauth_client.refresh_access_token(connector)

        row = _row(connector)
        assert row.oauth_client_id == "synthetic-client"
        assert _decoded(row.oauth_access_token) == "synthetic-access"
        assert _decoded(row.oauth_refresh_token) == "synthetic-refresh"

    def test_a_refresh_across_a_new_authorization_server_is_not_saved(
        self, user, workspace, old_server
    ):
        connector = _connector(user, workspace)
        old_server.connector, old_server.repoint_on = connector, TOKEN_URL
        old_server.edit = _new_authorization_server

        with pytest.raises(FalconCredentialError):
            oauth_client.refresh_access_token(connector)

        row = _row(connector)
        assert row.server_url == OLD_SERVER_URL
        assert row.oauth_access_token == ""
        assert row.oauth_refresh_token == ""
        assert row.oauth_client_id == ""

    def test_a_refresh_across_a_repoint_and_back_is_not_saved(
        self, user, workspace, old_server
    ):
        connector = _connector(user, workspace)
        old_server.connector, old_server.repoint_on = connector, TOKEN_URL
        old_server.edit = _repoint_and_back

        with pytest.raises(FalconCredentialError):
            oauth_client.refresh_access_token(connector)

        row = _row(connector)
        assert row.server_url == OLD_SERVER_URL
        assert row.oauth_access_token == ""
        assert row.oauth_refresh_token == ""


def _expired_verified_connector(user, workspace):
    """A verified OAuth connector whose access token is due for a refresh."""
    return _connector(
        user,
        workspace,
        oauth_token_expires_at=timezone.now() - timedelta(minutes=5),
        is_verified=True,
        discovered_tools=[{"name": SERVER_TOOL}],
        enabled_tool_names=[SERVER_TOOL],
        last_error="",
    )


@pytest.mark.django_db
class TestRefreshLosingDuringACall:
    """A call whose token refresh loses to a newer sign-in at the same server
    answers that the connector changed. It sends nothing to the server (not
    even without a token) and leaves verification and the last error as they
    are stored."""

    @pytest.fixture
    def server(self, old_server, user, workspace):
        connector = _expired_verified_connector(user, workspace)
        old_server.connector, old_server.repoint_on = connector, TOKEN_URL
        old_server.edit = _newer_sign_in_same_registration
        # A call without a token is refused, as a real server would.
        old_server.status = 401
        return old_server

    @staticmethod
    def _calls_to_the_server(server):
        return [auth for url, auth in server.requests if url == OLD_SERVER_URL]

    @staticmethod
    def _assert_row_untouched_by_the_call(connector):
        row = _row(connector)
        assert row.server_url == OLD_SERVER_URL
        assert row.is_verified is True
        assert row.last_error == ""
        assert row.discovered_tools == [{"name": SERVER_TOOL}]
        assert row.enabled_tool_names == [SERVER_TOOL]
        # The newer sign-in is kept.
        assert _decoded(row.oauth_access_token) == NEWER_ACCESS
        assert _decoded(row.oauth_refresh_token) == NEWER_REFRESH

    def test_discover_answers_connector_changed(self, auth_client, server):
        connector = server.connector

        resp = auth_client.post(
            f"{LIST_URL}{connector.id}/discover/", {}, format="json"
        )

        assert resp.status_code == 409, resp.content
        assert AUTH_REQUIRED in resp.content.decode()
        assert TOKEN_URL in [url for url, _ in server.requests]
        assert self._calls_to_the_server(server) == []
        self._assert_row_untouched_by_the_call(connector)

    def test_proxy_discovery_answers_connector_changed(self, server):
        # The server is unchanged, so an error save would still land: the
        # call must not try one.
        connector = server.connector

        result = MCPConnectorProxy().discover_tools_sync(connector)

        assert result == {
            "success": False,
            "error": AUTH_REQUIRED,
            "code": AUTH_REQUIRED,
        }
        assert self._calls_to_the_server(server) == []
        self._assert_row_untouched_by_the_call(connector)

    def test_test_answers_connector_changed(self, auth_client, server):
        connector = server.connector

        resp = auth_client.post(f"{LIST_URL}{connector.id}/test/", {}, format="json")

        assert resp.status_code == 409, resp.content
        assert AUTH_REQUIRED in resp.content.decode()
        assert self._calls_to_the_server(server) == []
        self._assert_row_untouched_by_the_call(connector)

    def test_a_tool_call_answers_connector_changed(self, server):
        connector = server.connector

        result = MCPConnectorProxy().execute_tool_sync(connector, SERVER_TOOL, {})

        assert result["is_error"] is True
        assert result["code"] == AUTH_REQUIRED
        assert AUTH_REQUIRED in result["content"]
        assert self._calls_to_the_server(server) == []
        self._assert_row_untouched_by_the_call(connector)


@pytest.mark.django_db
class TestRefreshAfterTheViewCheck:
    """Discover and Test refresh a due token only after the view has checked
    that the caller may manage the connector: a caller it refuses sends
    nothing, not even a token request."""

    @pytest.mark.parametrize("action", ["discover", "test"])
    def test_a_caller_who_may_not_manage_sends_no_token_request(
        self, user, workspace, old_server, monkeypatch, action
    ):
        connector = _expired_verified_connector(user, workspace)
        refreshes = []
        monkeypatch.setattr(
            oauth_client, "refresh_access_token", lambda row: refreshes.append(row)
        )
        client = WorkspaceAwareAPIClient()
        client.force_authenticate(user=_member(workspace))
        client.set_workspace(workspace)

        resp = client.post(f"{LIST_URL}{connector.id}/{action}/", {}, format="json")

        assert resp.status_code == 403, resp.content
        assert views_connectors.CHANGE_NEEDS_OWNER_OR_ADMIN in resp.content.decode()
        assert refreshes == []
        assert old_server.requests == []
        assert _decoded(_row(connector).oauth_access_token) == "synthetic-access"


@pytest.mark.django_db
class TestStartingSignIn:
    def _connector(self, user, workspace):
        return _connector(
            user,
            workspace,
            oauth_server_metadata={},
            oauth_client_id="",
            oauth_client_secret="",
            oauth_access_token="",
            oauth_refresh_token="",
            oauth_token_expires_at=None,
        )

    def _authenticate(self, auth_client, connector):
        return auth_client.post(
            f"{LIST_URL}{connector.id}/authenticate/", {}, format="json"
        )

    def test_a_registration_answered_after_a_repoint_is_not_saved(
        self, auth_client, user, workspace, old_server
    ):
        connector = self._connector(user, workspace)
        old_server.connector, old_server.repoint_on = connector, REGISTER_URL

        resp = self._authenticate(auth_client, connector)

        assert resp.status_code == 409, resp.content
        assert AUTH_REQUIRED in resp.content.decode()
        assert "authorization_url" not in resp.json()
        _assert_row_keeps_the_repoint(connector)

    def test_with_no_repoint_the_registration_is_saved(
        self, auth_client, user, workspace, old_server
    ):
        connector = self._connector(user, workspace)

        resp = self._authenticate(auth_client, connector)

        assert resp.status_code == 200, resp.content
        assert resp.json()["authorization_url"].startswith(
            "https://auth.example.com/authorize?"
        )
        row = _row(connector)
        assert row.oauth_server_metadata == METADATA
        assert row.oauth_client_id == OLD_CLIENT_ID
        assert _decoded(row.oauth_client_secret) == OLD_CLIENT_SECRET
        assert row.oauth_state != ""
        assert row.oauth_code_verifier != ""


@pytest.mark.django_db
class TestFinishingSignIn:
    def _connector(self, user, workspace):
        return _connector(
            user,
            workspace,
            oauth_access_token="",
            oauth_refresh_token="",
            oauth_token_expires_at=None,
            oauth_code_verifier="synthetic-verifier",
            oauth_state=STATE,
        )

    def _callback(self, auth_client, connector):
        return auth_client.get(
            f"{LIST_URL}{connector.id}/oauth/callback/",
            {"code": "synthetic-code", "state": STATE},
        )

    def test_tokens_answered_after_a_repoint_are_not_saved(
        self, auth_client, user, workspace, old_server
    ):
        connector = self._connector(user, workspace)
        old_server.connector, old_server.repoint_on = connector, TOKEN_URL

        resp = self._callback(auth_client, connector)

        assert resp.status_code == 409
        assert AUTH_REQUIRED in resp.content.decode()
        _assert_row_keeps_the_repoint(connector)
        assert OLD_SERVER_URL not in [url for url, _ in old_server.requests]

    def test_with_no_repoint_the_tokens_are_saved(
        self, auth_client, user, workspace, old_server
    ):
        connector = self._connector(user, workspace)

        resp = self._callback(auth_client, connector)

        assert resp.status_code == 200, resp.content
        row = _row(connector)
        assert _decoded(row.oauth_access_token) == NEW_ACCESS
        assert _decoded(row.oauth_refresh_token) == NEW_REFRESH
        assert row.oauth_state == ""
        assert row.is_verified is True
        assert row.discovered_tools == [{"name": SERVER_TOOL}]

    def test_tokens_answered_after_a_newer_sign_in_started_are_not_saved(
        self, auth_client, user, workspace, old_server
    ):
        connector = self._connector(user, workspace)
        old_server.connector, old_server.repoint_on = connector, TOKEN_URL
        old_server.edit = _start_newer_sign_in

        resp = self._callback(auth_client, connector)

        assert resp.status_code == 409
        assert AUTH_REQUIRED in resp.content.decode()
        row = _row(connector)
        assert row.server_url == OLD_SERVER_URL
        assert row.oauth_access_token == ""
        assert row.oauth_refresh_token == ""
        assert row.oauth_state == NEWER_STATE
        assert row.is_verified is False


@pytest.mark.django_db
class TestToolSelection:
    def _select(self, auth_client, connector, names):
        return auth_client.patch(
            f"{LIST_URL}{connector.id}/tools/",
            {"enabled_tool_names": names},
            format="json",
        )

    def test_a_selection_made_across_a_repoint_is_not_saved(
        self, auth_client, user, workspace, monkeypatch
    ):
        connector = _connector(
            user,
            workspace,
            auth_type="none",
            discovered_tools=[{"name": SERVER_TOOL}],
            enabled_tool_names=[],
        )
        real_is_valid = views_connectors.MCPConnectorToolsSerializer.is_valid

        def repoint_then_validate(serializer, *args, **kwargs):
            _repoint(connector)
            return real_is_valid(serializer, *args, **kwargs)

        monkeypatch.setattr(
            views_connectors.MCPConnectorToolsSerializer,
            "is_valid",
            repoint_then_validate,
        )

        resp = self._select(auth_client, connector, [SERVER_TOOL])

        assert resp.status_code == 409, resp.content
        assert AUTH_REQUIRED in resp.content.decode()
        _assert_row_keeps_the_repoint(connector)

    def test_with_no_repoint_the_selection_is_saved(self, auth_client, user, workspace):
        connector = _connector(
            user,
            workspace,
            auth_type="none",
            discovered_tools=[{"name": SERVER_TOOL}],
            enabled_tool_names=[],
        )

        resp = self._select(auth_client, connector, [SERVER_TOOL])

        assert resp.status_code == 200, resp.content
        assert _row(connector).enabled_tool_names == [SERVER_TOOL]


class TestDiscovery:
    def _discover(self, auth_client, connector):
        return auth_client.post(
            f"{LIST_URL}{connector.id}/discover/", {}, format="json"
        )

    def test_tools_answered_after_a_repoint_are_not_saved(
        self, auth_client, user, workspace, old_server
    ):
        connector = _connector(user, workspace, auth_type="none")
        old_server.connector, old_server.repoint_on = connector, OLD_SERVER_URL

        resp = self._discover(auth_client, connector)

        assert resp.status_code == 409, resp.content
        assert AUTH_REQUIRED in resp.content.decode()
        _assert_row_keeps_the_repoint(connector)

    def test_with_no_repoint_the_tools_are_saved(
        self, auth_client, user, workspace, old_server
    ):
        connector = _connector(user, workspace, auth_type="none")

        resp = self._discover(auth_client, connector)

        assert resp.status_code == 200, resp.content
        row = _row(connector)
        assert row.discovered_tools == [{"name": SERVER_TOOL}]
        assert row.enabled_tool_names == [SERVER_TOOL]
        assert row.is_verified is True

    def test_an_error_answered_after_a_repoint_is_not_saved(
        self, auth_client, user, workspace, old_server
    ):
        connector = _connector(user, workspace, auth_type="none")
        old_server.connector, old_server.repoint_on = connector, OLD_SERVER_URL
        old_server.status = 500

        resp = self._discover(auth_client, connector)

        assert resp.status_code == 502, resp.content
        _assert_row_keeps_the_repoint(connector)
        assert _row(connector).last_error == ""

    # database_sync_to_async closes stale connections around each call, which
    # would close the test's own connection inside a non-transactional test.
    @pytest.mark.django_db(transaction=True)
    def test_tools_answered_to_the_async_discovery_after_a_repoint_are_not_saved(
        self, user, workspace, monkeypatch
    ):
        # The async discovery Falcon's chat uses saves through the same
        # checked save as the view's discovery.
        connector = _connector(user, workspace, auth_type="none")
        proxy = MCPConnectorProxy()

        async def tools_after_a_repoint(record, payload, headers, needs):
            await database_sync_to_async(_repoint)(record)
            return OLD_SERVER_URL, {
                "jsonrpc": "2.0",
                "id": payload["id"],
                "result": {"tools": [{"name": SERVER_TOOL}]},
            }

        monkeypatch.setattr(proxy, "_async_post_with_fallback", tools_after_a_repoint)

        result = async_to_sync(proxy.discover_tools)(connector)

        assert result == {
            "success": False,
            "error": AUTH_REQUIRED,
            "code": AUTH_REQUIRED,
        }
        _assert_row_keeps_the_repoint(connector)

    @pytest.mark.django_db(transaction=True)
    def test_with_no_repoint_the_async_discovery_saves_the_tools(
        self, user, workspace, monkeypatch
    ):
        connector = _connector(user, workspace, auth_type="none")
        proxy = MCPConnectorProxy()

        async def tools(record, payload, headers, needs):
            return OLD_SERVER_URL, {
                "jsonrpc": "2.0",
                "id": payload["id"],
                "result": {"tools": [{"name": SERVER_TOOL}]},
            }

        monkeypatch.setattr(proxy, "_async_post_with_fallback", tools)

        result = async_to_sync(proxy.discover_tools)(connector)

        assert result == {
            "success": True,
            "tools": [{"name": SERVER_TOOL}],
            "count": 1,
        }
        row = _row(connector)
        assert row.discovered_tools == [{"name": SERVER_TOOL}]
        assert row.enabled_tool_names == [SERVER_TOOL]
        assert row.is_verified is True


@pytest.mark.django_db
class TestAuthenticateWithoutOAuth:
    def _authenticate(self, auth_client, connector):
        return auth_client.post(
            f"{LIST_URL}{connector.id}/authenticate/", {}, format="json"
        )

    def test_a_check_answered_after_a_repoint_is_not_saved(
        self, auth_client, user, workspace, old_server
    ):
        connector = _connector(
            user,
            workspace,
            auth_type="bearer",
            auth_header_value=encrypt_token("synthetic-header-value"),
        )
        old_server.connector, old_server.repoint_on = connector, OLD_SERVER_URL

        resp = self._authenticate(auth_client, connector)

        assert resp.status_code == 409, resp.content
        assert AUTH_REQUIRED in resp.content.decode()
        _assert_row_keeps_the_repoint(connector)
        assert _row(connector).auth_header_value == ""

    def test_a_detected_sign_in_type_after_a_repoint_is_not_saved(
        self, auth_client, user, workspace, old_server
    ):
        connector = _connector(user, workspace, auth_type="none")
        old_server.connector, old_server.repoint_on = connector, OLD_SERVER_URL
        old_server.status = 401

        resp = self._authenticate(auth_client, connector)

        assert resp.status_code == 409, resp.content
        assert AUTH_REQUIRED in resp.content.decode()
        _assert_row_keeps_the_repoint(connector)
        assert _row(connector).auth_type == "none"


@pytest.mark.django_db
class TestSaveIfTargetUnchanged:
    def test_saves_while_the_row_points_at_the_loaded_server(self, user, workspace):
        connector = _connector(user, workspace)
        connector.last_error = "synthetic error"

        saved = connector.save_if_target_unchanged(
            (OLD_SERVER_URL, "streamable_http"), ["last_error"]
        )

        assert saved is True
        assert _row(connector).last_error == "synthetic error"

    def test_writes_nothing_once_the_row_points_elsewhere(self, user, workspace):
        connector = _connector(user, workspace)
        _repoint(connector)
        connector.oauth_access_token = oauth_client._encode_token(NEW_ACCESS)

        saved = connector.save_if_target_unchanged(
            (OLD_SERVER_URL, "streamable_http"), ["oauth_access_token"]
        )

        assert saved is False
        _assert_row_keeps_the_repoint(connector)
        assert connector.oauth_access_token == ""


def _verified_connector(user, workspace):
    return _connector(
        user,
        workspace,
        auth_type="bearer",
        auth_header_value=encrypt_token("synthetic-header-value"),
        is_verified=True,
        discovered_tools=[{"name": SERVER_TOOL}],
        enabled_tool_names=[SERVER_TOOL],
        last_discovery_at=timezone.now(),
    )


@pytest.mark.django_db
class TestRepointResetsVerification:
    def test_a_repoint_forgets_verification_and_tools(
        self, auth_client, user, workspace, dns
    ):
        connector = _verified_connector(user, workspace)

        resp = auth_client.patch(
            f"{LIST_URL}{connector.id}/", {"server_url": NEW_SERVER_URL}, format="json"
        )

        assert resp.status_code == 200, resp.content
        row = _row(connector)
        assert row.is_verified is False
        assert row.discovered_tools == []
        assert row.enabled_tool_names == []
        assert row.last_discovery_at is None

    def test_a_rename_keeps_verification_and_tools(
        self, auth_client, user, workspace, dns
    ):
        connector = _verified_connector(user, workspace)

        resp = auth_client.patch(
            f"{LIST_URL}{connector.id}/", {"name": "Renamed connector"}, format="json"
        )

        assert resp.status_code == 200, resp.content
        row = _row(connector)
        assert row.is_verified is True
        assert row.discovered_tools == [{"name": SERVER_TOOL}]
        assert row.enabled_tool_names == [SERVER_TOOL]


@pytest.fixture
def staff_client(workspace):
    """A Django client signed in to the admin as a staff superuser."""
    staff = User.objects.create(
        email=f"staff-{uuid.uuid4().hex[:8]}@futureagi.com",
        name="Staff",
        organization=workspace.organization,
        is_active=True,
        is_staff=True,
        is_superuser=True,
    )
    client = Client()
    client.force_login(staff)
    return client


def _change_url(connector):
    return reverse("admin:falcon_ai_mcpconnector_change", args=[connector.pk])


def _load_change_page(client, connector):
    """Opens the admin change page and returns what its form would post: the
    values (and the version) the page was loaded with."""
    resp = client.get(_change_url(connector))
    assert resp.status_code == 200
    form = resp.context["adminform"].form
    data = {"_save": "Save"}
    for name in form.fields:
        value = form[name].value()
        if value is None or value is False:
            continue
        data[name] = "on" if value is True else value
    return data


def _messages(resp):
    return [str(message) for message in get_messages(resp.wsgi_request)]


CONNECTOR_PAGE_STALE = (
    "This connector changed after the page was loaded. Reload and try again."
)


# Verification and tools, as a page showing a verified connector would post
# them if they were still form fields.
VERIFIED_POST = {
    "is_verified": "on",
    "discovered_tools": json.dumps([{"name": SERVER_TOOL}]),
    "enabled_tool_names": json.dumps([SERVER_TOOL]),
}


@pytest.mark.django_db
class TestAdminSave:
    def test_an_admin_repoint_clears_credentials_and_tools(
        self, staff_client, user, workspace
    ):
        connector = _verified_connector(user, workspace)
        data = _load_change_page(staff_client, connector)
        data["server_url"] = NEW_SERVER_URL

        resp = staff_client.post(_change_url(connector), data)

        assert resp.status_code == 302, resp.content
        _assert_row_keeps_the_repoint(connector)
        assert _row(connector).auth_header_value == ""

    def test_an_admin_rename_keeps_credentials_and_tools(
        self, staff_client, user, workspace
    ):
        connector = _verified_connector(user, workspace)
        before = _row(connector)
        data = _load_change_page(staff_client, connector)
        data["name"] = "Renamed connector"

        resp = staff_client.post(_change_url(connector), data)

        assert resp.status_code == 302, resp.content
        assert CONNECTOR_PAGE_STALE not in _messages(resp)
        row = _row(connector)
        assert row.name == "Renamed connector"
        assert row.server_url == OLD_SERVER_URL
        assert row.oauth_access_token == before.oauth_access_token
        assert row.oauth_refresh_token == before.oauth_refresh_token
        assert row.auth_header_value == before.auth_header_value
        assert row.discovered_tools == [{"name": SERVER_TOOL}]
        assert row.is_verified is True

    def test_a_page_loaded_before_a_repoint_is_refused(
        self, staff_client, user, workspace
    ):
        connector = _verified_connector(user, workspace)
        data = _load_change_page(staff_client, connector)  # still shows A
        _repoint(connector)  # then the connector is pointed at B
        data["name"] = "Renamed connector"

        resp = staff_client.post(_change_url(connector), data)

        assert resp.status_code == 200
        assert "__all__" in resp.context["adminform"].form.errors
        assert CONNECTOR_PAGE_STALE in resp.content.decode()
        _assert_row_keeps_the_repoint(connector)
        row = _row(connector)
        assert row.name == "Synthetic connector"
        assert row.auth_header_value == ""

    def test_a_page_loaded_before_a_repoint_and_back_cannot_restore_trust(
        self, staff_client, user, workspace
    ):
        connector = _verified_connector(user, workspace)
        data = _load_change_page(staff_client, connector)  # verified, at A
        _repoint_and_back(connector)  # A to B to A: everything cleared
        data.update(VERIFIED_POST)

        resp = staff_client.post(_change_url(connector), data)

        assert resp.status_code == 200
        assert CONNECTOR_PAGE_STALE in resp.content.decode()
        row = _row(connector)
        assert row.server_url == OLD_SERVER_URL
        assert row.is_verified is False
        assert row.discovered_tools == []
        assert row.enabled_tool_names == []
        assert row.last_discovery_at is None
        assert row.oauth_access_token == ""
        assert row.auth_header_value == ""

    def test_verification_and_tools_cannot_be_set_from_a_fresh_page(
        self, staff_client, user, workspace
    ):
        connector = _verified_connector(user, workspace)
        _repoint_and_back(connector)
        data = _load_change_page(staff_client, connector)
        data["name"] = "Renamed connector"
        data.update(VERIFIED_POST)

        resp = staff_client.post(_change_url(connector), data)

        assert resp.status_code == 302, resp.content
        row = _row(connector)
        assert row.name == "Renamed connector"
        assert row.is_verified is False
        assert row.discovered_tools == []
        assert row.enabled_tool_names == []

    def test_an_edit_landing_after_the_form_check_is_refused(
        self, staff_client, user, workspace, monkeypatch
    ):
        connector = _verified_connector(user, workspace)
        data = _load_change_page(staff_client, connector)
        data["name"] = "Renamed connector"
        real_save_form = MCPConnectorAdmin.save_form

        def save_form_after_another_edit(model_admin, request, form, change):
            # The repoint lands after the form was checked, before the save.
            _repoint(connector)
            return real_save_form(model_admin, request, form, change)

        monkeypatch.setattr(
            MCPConnectorAdmin, "save_form", save_form_after_another_edit
        )

        resp = staff_client.post(_change_url(connector), data)

        assert resp.status_code == 302
        assert resp["Location"] == _change_url(connector)
        assert _messages(resp) == [CONNECTOR_PAGE_STALE]
        _assert_row_keeps_the_repoint(connector)
        assert _row(connector).name == "Synthetic connector"
        assert not LogEntry.objects.filter(object_id=str(connector.pk)).exists()

    def test_the_form_leaves_credentials_and_verification_out(self, user):
        model_admin = MCPConnectorAdmin(MCPConnector, django_admin.site)
        request = RequestFactory().get("/admin/")
        request.user = user

        form_fields = set(model_admin.get_form(request).base_fields)

        assert form_fields.isdisjoint(CREDENTIAL_FORM_FIELDS)
        assert form_fields.isdisjoint(VERIFIED_POST)
        assert "last_discovery_at" not in form_fields
        assert {"name", "server_url", "transport"} <= form_fields


@pytest.mark.django_db
class TestAdminPageAfterOtherWriters:
    """The page version moves with each save the app itself makes: a page
    loaded before an edit through the connector API, or before a save through
    ``save_if_target_unchanged``, is refused and writes nothing."""

    def test_a_page_loaded_before_an_api_repoint_is_refused(
        self, staff_client, auth_client, user, workspace, dns
    ):
        connector = _verified_connector(user, workspace)
        data = _load_change_page(staff_client, connector)  # still shows A
        api = auth_client.patch(
            f"{LIST_URL}{connector.id}/", {"server_url": NEW_SERVER_URL}, format="json"
        )
        assert api.status_code == 200, api.content
        data["name"] = "Renamed connector"

        resp = staff_client.post(_change_url(connector), data)

        assert resp.status_code == 200
        assert CONNECTOR_PAGE_STALE in resp.content.decode()
        _assert_row_keeps_the_repoint(connector)
        assert _row(connector).name == "Synthetic connector"

    def test_a_page_loaded_before_an_api_rename_is_refused(
        self, staff_client, auth_client, user, workspace, dns
    ):
        # The rename leaves the server and transport alone: only the time of
        # the last save tells the page is out of date.
        connector = _verified_connector(user, workspace)
        data = _load_change_page(staff_client, connector)  # old name, active
        api = auth_client.patch(
            f"{LIST_URL}{connector.id}/", {"name": "Renamed by API"}, format="json"
        )
        assert api.status_code == 200, api.content
        data.pop("is_active")  # the staff edit: switch the connector off

        resp = staff_client.post(_change_url(connector), data)

        assert resp.status_code == 200
        assert CONNECTOR_PAGE_STALE in resp.content.decode()
        row = _row(connector)
        assert row.name == "Renamed by API"
        assert row.is_active is True

    def test_a_page_loaded_before_a_checked_save_is_refused(
        self, staff_client, user, workspace, old_server
    ):
        # A token refresh saves through save_if_target_unchanged and changes
        # no field on the page: only the time of the last save moves.
        connector = _verified_connector(user, workspace)
        data = _load_change_page(staff_client, connector)
        oauth_client.refresh_access_token(_row(connector))
        assert _decoded(_row(connector).oauth_access_token) == NEW_ACCESS
        data["name"] = "Renamed connector"

        resp = staff_client.post(_change_url(connector), data)

        assert resp.status_code == 200
        assert CONNECTOR_PAGE_STALE in resp.content.decode()
        assert _row(connector).name == "Synthetic connector"


@pytest.mark.django_db
class TestConcurrentEdits:
    def test_a_stale_edit_never_pairs_the_old_url_with_a_newer_header(
        self, auth_client, user, workspace, dns, monkeypatch
    ):
        connector = _connector(
            user,
            workspace,
            auth_type="bearer",
            auth_header_value=encrypt_token("synthetic-old-header"),
        )
        real_check = views_connectors._can_manage_connector
        checks = []

        def check_after_another_edit(request, target):
            # Another edit (new server and header) lands after this request
            # first read the connector.
            if not checks:
                _repoint_with_header(connector)
            checks.append(target.server_url)
            return real_check(request, target)

        monkeypatch.setattr(
            views_connectors, "_can_manage_connector", check_after_another_edit
        )

        # Sent by someone who still sees the old server.
        resp = auth_client.patch(
            f"{LIST_URL}{connector.id}/",
            {"name": "Renamed connector", "server_url": OLD_SERVER_URL},
            format="json",
        )

        assert resp.status_code == 409, resp.content
        assert AUTH_REQUIRED in resp.content.decode()
        row = _row(connector)
        assert row.server_url == NEW_SERVER_URL
        assert decrypt_token(row.auth_header_value) == "synthetic-new-header"

    def test_with_no_other_edit_a_new_header_is_kept(
        self, auth_client, user, workspace, dns
    ):
        connector = _connector(user, workspace, auth_type="bearer")

        resp = auth_client.patch(
            f"{LIST_URL}{connector.id}/",
            {"server_url": NEW_SERVER_URL, "auth_header_value": "synthetic-header"},
            format="json",
        )

        assert resp.status_code == 200, resp.content
        row = _row(connector)
        assert row.server_url == NEW_SERVER_URL
        assert decrypt_token(row.auth_header_value) == "synthetic-header"


@pytest.mark.django_db
class TestRediscoveredMetadata:
    def _authenticate(self, auth_client, connector):
        return auth_client.post(
            f"{LIST_URL}{connector.id}/authenticate/", {}, format="json"
        )

    def test_another_authorization_server_starts_registration_again(
        self, auth_client, user, workspace, old_server
    ):
        connector = _connector(
            user,
            workspace,
            oauth_server_metadata={
                "issuer": "https://old-auth.example.com",
                "authorization_endpoint": "http://old-auth.example.com/authorize",
                "token_endpoint": "https://old-auth.example.com/token",
            },
        )

        resp = self._authenticate(auth_client, connector)

        assert resp.status_code == 200, resp.content
        row = _row(connector)
        assert row.oauth_server_metadata == METADATA
        assert row.oauth_client_id == OLD_CLIENT_ID
        assert _decoded(row.oauth_client_secret) == OLD_CLIENT_SECRET
        assert row.oauth_access_token == ""
        assert row.oauth_refresh_token == ""
        assert row.oauth_token_expires_at is None
        assert REGISTER_URL in [url for url, _ in old_server.requests]

    def test_the_same_authorization_server_keeps_registration_and_grant(
        self, auth_client, user, workspace, old_server
    ):
        stale = {**METADATA, "authorization_endpoint": "http://auth.example.com/a"}
        connector = _connector(user, workspace, oauth_server_metadata=stale)

        resp = self._authenticate(auth_client, connector)

        assert resp.status_code == 200, resp.content
        row = _row(connector)
        assert row.oauth_server_metadata == METADATA
        assert row.oauth_client_id == "synthetic-client"
        assert _decoded(row.oauth_access_token) == "synthetic-access"
        assert REGISTER_URL not in [url for url, _ in old_server.requests]


def _person(workspace, org_role, org_level, ws_role=None, ws_level=None):
    organization = workspace.organization
    person = User.objects.create_user(
        email=f"person-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Test person",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    org_membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=person,
        organization=organization,
        defaults={"role": org_role, "level": org_level, "is_active": True},
    )
    if ws_role is not None:
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=person,
            workspace=workspace,
            defaults={
                "role": ws_role,
                "level": ws_level,
                "is_active": True,
                "organization_membership": org_membership,
            },
        )
    return person


def _member(workspace):
    return _person(
        workspace,
        OrganizationRoles.MEMBER,
        Level.MEMBER,
        OrganizationRoles.WORKSPACE_MEMBER,
        Level.WORKSPACE_MEMBER,
    )


def _legacy_workspace_admin_role(workspace):
    """An organization membership that stores the old workspace-admin role
    name and no numeric level; a Workspace Member here."""
    return _person(
        workspace,
        OrganizationRoles.WORKSPACE_ADMIN,
        None,
        OrganizationRoles.WORKSPACE_MEMBER,
        Level.WORKSPACE_MEMBER,
    )


def _listed_without_workspace(person, organization):
    request = APIRequestFactory().get(LIST_URL)
    force_authenticate(request, user=person)
    request.organization = organization
    request.workspace = None
    clear_workspace_context()
    response = MCPConnectorListView.as_view()(request)
    assert response.status_code == 200
    return [str(item["id"]) for item in response.data["results"]]


@pytest.mark.django_db
class TestListWithoutWorkspace:
    def test_a_member_sees_no_workspace_connectors(self, user, workspace):
        _connector(user, workspace)

        listed = _listed_without_workspace(_member(workspace), workspace.organization)

        assert listed == []

    def test_an_org_admin_sees_them(self, user, workspace):
        connector = _connector(user, workspace)
        org_admin = _person(workspace, OrganizationRoles.ADMIN, Level.ADMIN)

        listed = _listed_without_workspace(org_admin, workspace.organization)

        assert listed == [str(connector.id)]


@pytest.mark.django_db
class TestLegacyWorkspaceAdminRole:
    def test_it_does_not_make_an_org_admin(self, workspace):
        person = _legacy_workspace_admin_role(workspace)

        assert views_connectors._is_org_admin(person, workspace.organization) is False

    def test_a_legacy_org_admin_role_still_does(self, workspace):
        person = _person(workspace, OrganizationRoles.ADMIN, None)

        assert views_connectors._is_org_admin(person, workspace.organization) is True

    def test_it_cannot_edit_a_connector_it_did_not_add(self, user, workspace, dns):
        connector = _connector(user, workspace)
        client = WorkspaceAwareAPIClient()
        client.force_authenticate(user=_legacy_workspace_admin_role(workspace))
        client.set_workspace(workspace)

        resp = client.patch(
            f"{LIST_URL}{connector.id}/", {"name": "Renamed connector"}, format="json"
        )

        assert resp.status_code == 403, resp.content
        assert _row(connector).name == "Synthetic connector"

    def test_it_does_not_list_workspace_connectors_without_one(self, user, workspace):
        _connector(user, workspace)
        person = _legacy_workspace_admin_role(workspace)

        assert _listed_without_workspace(person, workspace.organization) == []


@pytest.fixture
def recorded_urls(monkeypatch):
    urls = []

    def handler(request):
        urls.append(str(request.url))
        return httpx.Response(404)

    monkeypatch.setattr(
        outbound,
        "client",
        lambda timeout: httpx.Client(transport=httpx.MockTransport(handler)),
    )
    return urls


def _unsaved_connector(server_url, transport, **credentials):
    fields = {
        "id": None,
        "name": "Synthetic connector",
        "server_url": server_url,
        "transport": transport,
        "auth_type": "none",
        "auth_header_name": "Authorization",
        "auth_header_value": "",
        "oauth_access_token": "",
        "oauth_refresh_token": "",
        "oauth_token_expires_at": None,
    }
    fields.update(credentials)
    return SimpleNamespace(**fields)


CREDENTIALS = {
    "header": {
        "auth_type": "bearer",
        "auth_header_value": oauth_client._encode_token("synthetic-header"),
    },
    "access_token": {
        "auth_type": "oauth",
        "oauth_access_token": oauth_client._encode_token("synthetic-access"),
    },
    "refresh_token": {
        "oauth_refresh_token": oauth_client._encode_token("synthetic-refresh"),
    },
}
CONFIGURED = [
    ("https://mcp.example.com/api", "streamable_http"),
    ("https://mcp.example.com/sse", "sse"),
]


class TestCredentialsStayOnTheConfiguredUrl:
    @pytest.mark.parametrize("credential", list(CREDENTIALS))
    @pytest.mark.parametrize("server_url, transport", CONFIGURED)
    def test_a_connector_with_a_credential_calls_only_its_url(
        self, recorded_urls, credential, server_url, transport
    ):
        connector = _unsaved_connector(server_url, transport, **CREDENTIALS[credential])

        result = MCPConnectorProxy().test_connection_sync(connector)

        assert result["success"] is False
        assert recorded_urls == [server_url]

    @pytest.mark.parametrize(
        "server_url, transport, tried",
        [
            (
                "https://mcp.example.com/api",
                "streamable_http",
                ["https://mcp.example.com/api", "https://mcp.example.com/api/mcp"],
            ),
            (
                "https://mcp.example.com/sse",
                "sse",
                ["https://mcp.example.com/mcp", "https://mcp.example.com/sse"],
            ),
        ],
    )
    def test_a_connector_without_credentials_still_tries_other_paths(
        self, recorded_urls, server_url, transport, tried
    ):
        connector = _unsaved_connector(server_url, transport)

        result = MCPConnectorProxy().test_connection_sync(connector)

        assert result["success"] is False
        assert recorded_urls == tried
