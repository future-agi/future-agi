"""Who may change an MCP connector, and what happens to its credentials when
its server changes.

Changing, deleting, testing, discovering on or signing in a connector is open
to the person who added it, a workspace admin and an organization admin or
owner. Any other member, a Viewer included, gets a 403 and nothing changes.

When the server URL or the transport changes, the stored OAuth tokens, any
OAuth sign-in in progress, the OAuth client registration and the stored header
value are cleared in the same save, so they are never sent to the new server.
A header value sent with the same request is kept.

A request without a workspace reaches a connector only for an organization
admin or owner; anyone else gets a 404, as for a connector in another
workspace.

All servers, tokens and header values here are synthetic. Clients are forced
signed in, so the view's own rule is what is tested.
"""

import socket
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentcc.services.credential_manager import decrypt_token, encrypt_token
from conftest import WorkspaceAwareAPIClient
from ee.falcon_ai import outbound, views_connectors
from ee.falcon_ai.mcp_proxy import MCPConnectorProxy
from ee.falcon_ai.models import MCPConnector
from ee.falcon_ai.views_connectors import (
    MCPConnectorAuthenticateView,
    MCPConnectorDetailView,
    MCPConnectorDiscoverView,
    MCPConnectorTestView,
    MCPConnectorToolsView,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.utils import ssrf_guard

LIST_URL = "/falcon-ai/mcp-connectors/"
PUBLIC_IP = "93.184.216.34"
SERVER_URL = "https://mcp.example.com/mcp"
OTHER_SERVER_URL = "https://mcp.example.net/mcp"
SAME_HOST_OTHER_PATH = "https://mcp.example.com/v2/mcp"
HEADER_VALUE = "synthetic-header-value"
NEW_HEADER_VALUE = "synthetic-new-header-value"
TOOL = "synthetic_tool"

PEOPLE = {
    "viewer": (
        OrganizationRoles.MEMBER_VIEW_ONLY,
        Level.VIEWER,
        OrganizationRoles.WORKSPACE_VIEWER,
        Level.WORKSPACE_VIEWER,
    ),
    "member": (
        OrganizationRoles.MEMBER,
        Level.MEMBER,
        OrganizationRoles.WORKSPACE_MEMBER,
        Level.WORKSPACE_MEMBER,
    ),
    "workspace_admin": (
        OrganizationRoles.MEMBER,
        Level.MEMBER,
        OrganizationRoles.WORKSPACE_ADMIN,
        Level.WORKSPACE_ADMIN,
    ),
    # No workspace row: the organization role alone grants admin.
    "org_admin": (OrganizationRoles.ADMIN, Level.ADMIN, None, None),
}

CREDENTIAL_FIELDS = (
    "auth_header_value",
    "oauth_access_token",
    "oauth_refresh_token",
    "oauth_token_expires_at",
    "oauth_code_verifier",
    "oauth_state",
    "oauth_initiated_by",
    "oauth_client_id",
    "oauth_client_secret",
    "oauth_server_metadata",
)
STORED_FIELDS = (
    "name",
    "server_url",
    "transport",
    "auth_type",
    "enabled_tool_names",
    "deleted",
    *CREDENTIAL_FIELDS,
)


@pytest.fixture
def dns(monkeypatch):
    """Answers lookups for the synthetic servers; any other host is looked up
    as usual."""
    table = {
        "mcp.example.com": [PUBLIC_IP],
        "mcp.example.net": [PUBLIC_IP],
    }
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


@pytest.fixture
def remote_calls(monkeypatch):
    """Stands in for the calls a connector makes to its server."""
    calls = []

    def discover(self, connector):
        calls.append(("discover", connector.server_url))
        return {"success": True, "count": 0, "tools": []}

    def test_connection(self, connector):
        calls.append(("test", connector.server_url))
        return {"success": True}

    monkeypatch.setattr(MCPConnectorProxy, "discover_tools_sync", discover)
    monkeypatch.setattr(MCPConnectorProxy, "test_connection_sync", test_connection)
    return calls


def _person(workspace, kind):
    org_role, org_level, ws_role, ws_level = PEOPLE[kind]
    organization = workspace.organization
    person = User.objects.create_user(
        email=f"{kind}-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name=f"Test {kind}",
        organization=organization,
        organization_role=org_role,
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


def _client(person, workspace):
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=person)
    client.set_workspace(workspace)
    return client


def _connector(workspace, creator):
    return MCPConnector.objects.create(
        organization=workspace.organization,
        workspace=workspace,
        name="Synthetic connector",
        server_url=SERVER_URL,
        transport="streamable_http",
        auth_type="bearer",
        auth_header_name="Authorization",
        auth_header_value=encrypt_token(HEADER_VALUE),
        oauth_client_id="synthetic-client",
        oauth_client_secret="synthetic-client-secret",
        oauth_server_metadata={"token_endpoint": "https://auth.example.com/token"},
        oauth_access_token="synthetic-access",
        oauth_refresh_token="synthetic-refresh",
        oauth_token_expires_at=timezone.now() + timedelta(hours=1),
        oauth_code_verifier="synthetic-verifier",
        oauth_state="synthetic-state",
        oauth_initiated_by=creator,
        discovered_tools=[{"name": TOOL}],
        enabled_tool_names=[],
        created_by=creator,
    )


def _stored(connector):
    connector.refresh_from_db()
    return {field: getattr(connector, field) for field in STORED_FIELDS}


def _detail(connector):
    return f"{LIST_URL}{connector.id}/"


def _call(client, action, connector):
    url = _detail(connector)
    if action == "get":
        return client.get(url)
    if action == "edit":
        return client.patch(url, {"server_url": OTHER_SERVER_URL}, format="json")
    if action == "delete":
        return client.delete(url)
    if action == "tools":
        return client.patch(
            f"{url}tools/", {"enabled_tool_names": [TOOL]}, format="json"
        )
    return client.post(f"{url}{action}/", {}, format="json")


ACTIONS = ["edit", "delete", "tools", "discover", "test", "authenticate"]

# action: (method, view, path after the connector's own, body)
NO_WORKSPACE_ROUTES = {
    "get": ("get", MCPConnectorDetailView, "", None),
    "edit": ("patch", MCPConnectorDetailView, "", {"name": "Renamed connector"}),
    "delete": ("delete", MCPConnectorDetailView, "", None),
    "tools": (
        "patch",
        MCPConnectorToolsView,
        "tools/",
        {"enabled_tool_names": [TOOL]},
    ),
    "discover": ("post", MCPConnectorDiscoverView, "discover/", {}),
    "test": ("post", MCPConnectorTestView, "test/", {}),
    "authenticate": ("post", MCPConnectorAuthenticateView, "authenticate/", {}),
}


def _without_workspace(person, connector, action):
    """Calls ``action`` the way a request with an organization but no
    workspace arrives (a caller with no default workspace)."""
    method, view, suffix, body = NO_WORKSPACE_ROUTES[action]
    factory = APIRequestFactory()
    path = f"{_detail(connector)}{suffix}"
    if body is None:
        request = getattr(factory, method)(path)
    else:
        request = getattr(factory, method)(path, body, format="json")
    force_authenticate(request, user=person)
    request.organization = connector.organization
    request.workspace = None
    clear_workspace_context()
    return view.as_view()(request, connector_id=connector.id)


def _assert_credentials_cleared(stored, *, header_kept=False):
    assert stored["oauth_access_token"] == ""
    assert stored["oauth_refresh_token"] == ""
    assert stored["oauth_token_expires_at"] is None
    assert stored["oauth_code_verifier"] == ""
    assert stored["oauth_state"] == ""
    assert stored["oauth_initiated_by"] is None
    assert stored["oauth_client_id"] == ""
    assert stored["oauth_client_secret"] == ""
    assert stored["oauth_server_metadata"] == {}
    if not header_kept:
        assert stored["auth_header_value"] == ""


@pytest.mark.django_db
class TestWhoMayManage:
    @pytest.mark.parametrize("kind", ["viewer", "member"])
    @pytest.mark.parametrize("action", ACTIONS)
    def test_another_member_is_refused_and_nothing_changes(
        self, user, workspace, dns, remote_calls, kind, action
    ):
        connector = _connector(workspace, creator=user)
        before = _stored(connector)
        client = _client(_person(workspace, kind), workspace)

        resp = _call(client, action, connector)

        assert resp.status_code == 403, resp.content
        body = resp.json()
        assert body["status"] is False
        assert views_connectors.CHANGE_NEEDS_OWNER_OR_ADMIN in resp.content.decode()
        assert remote_calls == []
        assert _stored(connector) == before

    @pytest.mark.parametrize("action", ACTIONS)
    def test_the_creator_may_use_every_action(
        self, workspace, dns, remote_calls, action
    ):
        creator = _person(workspace, "org_admin")
        connector = _connector(workspace, creator=creator)

        resp = _call(_client(creator, workspace), action, connector)

        assert resp.status_code in (200, 204), resp.content

    def test_an_org_admin_who_did_not_add_it_may_edit(self, user, workspace, dns):
        connector = _connector(workspace, creator=user)
        org_admin = _person(workspace, "org_admin")

        resp = _client(org_admin, workspace).patch(
            _detail(connector), {"server_url": OTHER_SERVER_URL}, format="json"
        )

        assert resp.status_code == 200, resp.content
        stored = _stored(connector)
        assert stored["server_url"] == OTHER_SERVER_URL
        _assert_credentials_cleared(stored)

    def test_a_creator_who_lost_the_workspace_is_refused(
        self, workspace, dns, remote_calls
    ):
        creator = _person(workspace, "member")
        connector = _connector(workspace, creator=creator)
        WorkspaceMembership.no_workspace_objects.filter(
            user=creator, workspace=workspace
        ).update(is_active=False)
        before = _stored(connector)

        resp = _call(_client(creator, workspace), "edit", connector)

        assert resp.status_code == 403, resp.content
        assert _stored(connector) == before


@pytest.mark.django_db
class TestCredentialsFollowTheServer:
    def test_creator_changing_the_url_clears_every_credential(self, workspace, dns):
        creator = _person(workspace, "org_admin")
        connector = _connector(workspace, creator=creator)

        resp = _client(creator, workspace).patch(
            _detail(connector), {"server_url": OTHER_SERVER_URL}, format="json"
        )

        assert resp.status_code == 200, resp.content
        stored = _stored(connector)
        assert stored["server_url"] == OTHER_SERVER_URL
        _assert_credentials_cleared(stored)

    def test_a_new_header_value_sent_with_the_url_is_kept(self, user, workspace, dns):
        connector = _connector(workspace, creator=user)
        ws_admin = _person(workspace, "org_admin")

        resp = _client(ws_admin, workspace).patch(
            _detail(connector),
            {"server_url": OTHER_SERVER_URL, "auth_header_value": NEW_HEADER_VALUE},
            format="json",
        )

        assert resp.status_code == 200, resp.content
        stored = _stored(connector)
        assert stored["server_url"] == OTHER_SERVER_URL
        assert stored["auth_header_value"] != NEW_HEADER_VALUE
        assert decrypt_token(stored["auth_header_value"]) == NEW_HEADER_VALUE
        _assert_credentials_cleared(stored, header_kept=True)

    def test_an_empty_header_value_sent_with_the_url_clears_it(self, workspace, dns):
        creator = _person(workspace, "org_admin")
        connector = _connector(workspace, creator=creator)

        resp = _client(creator, workspace).patch(
            _detail(connector),
            {"server_url": OTHER_SERVER_URL, "auth_header_value": ""},
            format="json",
        )

        assert resp.status_code == 200, resp.content
        _assert_credentials_cleared(_stored(connector))

    def test_a_path_only_change_also_clears(self, workspace, dns):
        creator = _person(workspace, "org_admin")
        connector = _connector(workspace, creator=creator)

        resp = _client(creator, workspace).patch(
            _detail(connector), {"server_url": SAME_HOST_OTHER_PATH}, format="json"
        )

        assert resp.status_code == 200, resp.content
        stored = _stored(connector)
        assert stored["server_url"] == SAME_HOST_OTHER_PATH
        _assert_credentials_cleared(stored)

    def test_a_transport_change_clears(self, workspace, dns):
        creator = _person(workspace, "org_admin")
        connector = _connector(workspace, creator=creator)

        resp = _client(creator, workspace).patch(
            _detail(connector), {"transport": "sse"}, format="json"
        )

        assert resp.status_code == 200, resp.content
        stored = _stored(connector)
        assert stored["transport"] == "sse"
        _assert_credentials_cleared(stored)

    def test_a_name_only_change_keeps_credentials(self, workspace, dns):
        creator = _person(workspace, "org_admin")
        connector = _connector(workspace, creator=creator)
        before = _stored(connector)

        resp = _client(creator, workspace).patch(
            _detail(connector), {"name": "Renamed connector"}, format="json"
        )

        assert resp.status_code == 200, resp.content
        stored = _stored(connector)
        assert stored["name"] == "Renamed connector"
        for field in CREDENTIAL_FIELDS:
            assert stored[field] == before[field], field

    def test_resending_the_same_url_keeps_credentials(self, workspace, dns):
        creator = _person(workspace, "org_admin")
        connector = _connector(workspace, creator=creator)
        before = _stored(connector)

        resp = _client(creator, workspace).patch(
            _detail(connector),
            {"name": "Renamed connector", "server_url": SERVER_URL},
            format="json",
        )

        assert resp.status_code == 200, resp.content
        stored = _stored(connector)
        for field in CREDENTIAL_FIELDS:
            assert stored[field] == before[field], field


@pytest.mark.django_db
class TestRequestWithoutWorkspace:
    @pytest.mark.parametrize("kind", ["viewer", "member", "workspace_admin"])
    @pytest.mark.parametrize("action", list(NO_WORKSPACE_ROUTES))
    def test_a_non_admin_gets_not_found_and_nothing_changes(
        self, workspace, dns, remote_calls, kind, action
    ):
        # Even the person who added the connector is not let in this way.
        person = _person(workspace, kind)
        connector = _connector(workspace, creator=person)
        before = _stored(connector)

        resp = _without_workspace(person, connector, action)

        assert resp.status_code == 404
        assert remote_calls == []
        assert _stored(connector) == before

    def test_an_org_admin_still_reaches_it(self, user, workspace, dns):
        connector = _connector(workspace, creator=user)
        org_admin = _person(workspace, "org_admin")

        resp = _without_workspace(org_admin, connector, "get")

        assert resp.status_code == 200


@pytest.mark.django_db
class TestOtherWorkspace:
    @pytest.mark.parametrize("action", ["get", *ACTIONS])
    def test_a_connector_in_another_workspace_is_not_found(
        self, user, workspace, dns, remote_calls, action
    ):
        other = Workspace.objects.create(
            name="Other workspace",
            organization=workspace.organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        connector = _connector(other, creator=user)
        before = _stored(connector)
        client = _client(_person(workspace, "org_admin"), workspace)

        resp = _call(client, action, connector)

        assert resp.status_code == 404, resp.content
        assert remote_calls == []
        assert _stored(connector) == before


@pytest.mark.django_db
class TestConnectorWithoutWorkspace:
    """A connector with no workspace has no workspace admins."""

    @pytest.mark.parametrize(
        "kind, allowed",
        [("member", False), ("workspace_admin", False), ("org_admin", True)],
    )
    def test_only_org_admins_who_did_not_add_it_may_manage_it(
        self, user, workspace, kind, allowed
    ):
        connector = MCPConnector(organization=workspace.organization, created_by=user)
        request = SimpleNamespace(user=_person(workspace, kind))

        assert connector.workspace_id is None
        manage = views_connectors._can_manage_connector(request, connector)
        assert manage is allowed

    def test_its_creator_may_manage_it(self, workspace):
        creator = _person(workspace, "member")
        connector = MCPConnector(
            organization=workspace.organization, created_by=creator
        )

        manage = views_connectors._can_manage_connector(
            SimpleNamespace(user=creator), connector
        )
        assert manage is True


class TestCredentialHelpers:
    def test_any_change_of_url_or_transport_drops_credentials(self):
        same = (SERVER_URL, "streamable_http")
        follows = MCPConnector.credentials_follow_url

        assert not follows(same, same)
        assert follows(same, (OTHER_SERVER_URL, "streamable_http"))
        assert follows(same, (SAME_HOST_OTHER_PATH, "streamable_http"))
        assert follows(same, (SERVER_URL, "sse"))

    def test_clear_credentials_names_every_field_it_clears(self):
        connector = MCPConnector(
            auth_header_value="synthetic",
            oauth_access_token="synthetic",
            oauth_refresh_token="synthetic",
            oauth_token_expires_at=timezone.now(),
            oauth_code_verifier="synthetic",
            oauth_state="synthetic",
            oauth_client_id="synthetic",
            oauth_client_secret="synthetic",
            oauth_server_metadata={"issuer": "https://auth.example.com"},
        )

        cleared = connector.clear_credentials()

        assert sorted(cleared) == sorted(CREDENTIAL_FIELDS)
        _assert_credentials_cleared(
            {field: getattr(connector, field) for field in CREDENTIAL_FIELDS}
        )

    def test_clear_credentials_can_keep_the_header_value(self):
        connector = MCPConnector(auth_header_value="synthetic")

        cleared = connector.clear_credentials(keep_header_value=True)

        assert "auth_header_value" not in cleared
        assert connector.auth_header_value == "synthetic"
