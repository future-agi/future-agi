"""Moving an OAuth connector to another origin drops the authorization it
held; edits that keep the origin keep it."""

import socket
from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from django.contrib import admin
from django.utils import timezone

from agentcc.services.credential_manager import decrypt_token, encrypt_token
from ee.falcon_ai import outbound
from ee.falcon_ai.admin import MCPConnectorAdmin
from ee.falcon_ai.models import MCPConnector
from ee.falcon_ai.oauth_client import _encode_token, same_origin
from tfc.utils import ssrf_guard

LIST_URL = "/falcon-ai/mcp-connectors/"
PUBLIC_IP = "93.184.216.34"
HOST_A = "alpha.example.com"
HOST_B = "beta.example.com"
URL_A = f"https://{HOST_A}/mcp"
URL_B = f"https://{HOST_B}/mcp"
TOKEN_A = "alpha-access-token"


def _metadata(host):
    return {
        "issuer": f"https://{host}",
        "authorization_endpoint": f"https://{host}/authorize",
        "token_endpoint": f"https://{host}/token",
        "registration_endpoint": f"https://{host}/register",
    }


class FakeServers:
    """Two MCP servers, each with its own OAuth issuer."""

    def __init__(self):
        self.requests = []

    def handler(self, request):
        self.requests.append(request)
        host = request.url.host
        path = request.url.path
        if path == "/.well-known/oauth-authorization-server":
            return httpx.Response(200, json=_metadata(host))
        if path == "/register":
            return httpx.Response(201, json={"client_id": f"client-{host}"})
        if path == "/mcp":
            if "authorization" not in request.headers:
                return httpx.Response(401)
            return httpx.Response(
                200, json={"jsonrpc": "2.0", "id": 1, "result": {"tools": []}}
            )
        return httpx.Response(404)

    def to(self, host):
        return [r for r in self.requests if r.url.host == host]


@pytest.fixture
def dns(monkeypatch):
    table = {HOST_A: [PUBLIC_IP], HOST_B: [PUBLIC_IP]}

    def getaddrinfo(host, port, *args, **kwargs):
        if host not in table:
            raise socket.gaierror(socket.EAI_NONAME, "not known")
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 0))
            for ip in table[host]
        ]

    monkeypatch.setattr(ssrf_guard.socket, "getaddrinfo", getaddrinfo)
    monkeypatch.delenv(outbound.ALLOW_PRIVATE_ENV, raising=False)
    return table


@pytest.fixture
def servers(monkeypatch, dns):
    fake = FakeServers()

    def make_client(timeout):
        return httpx.Client(
            transport=httpx.MockTransport(fake.handler), timeout=timeout
        )

    monkeypatch.setattr(outbound, "client", make_client)
    monkeypatch.setattr(outbound, "redirecting_client", make_client)
    return fake


def _authorized_connector(user, workspace):
    return MCPConnector.objects.create(
        organization=user.organization,
        workspace=workspace,
        name="Docs",
        server_url=URL_A,
        auth_type="oauth",
        oauth_client_id=f"client-{HOST_A}",
        oauth_client_secret=_encode_token("alpha-client-secret"),
        oauth_server_metadata=_metadata(HOST_A),
        oauth_access_token=_encode_token(TOKEN_A),
        oauth_refresh_token=_encode_token("alpha-refresh-token"),
        oauth_token_expires_at=timezone.now() + timedelta(hours=1),
        oauth_state="pending-state",
        oauth_code_verifier="pending-verifier",
        is_verified=True,
        created_by=user,
    )


def _detail(connector):
    return f"{LIST_URL}{connector.id}/"


@pytest.mark.django_db
class TestChangingTheOrigin:
    @pytest.mark.parametrize(
        "new_url",
        [URL_B, f"https://{HOST_A}:8443/mcp", f"http://{HOST_A}/mcp"],
    )
    def test_connector_requires_authorization_again(
        self, auth_client, user, workspace, servers, new_url
    ):
        connector = _authorized_connector(user, workspace)

        resp = auth_client.patch(
            _detail(connector), {"server_url": new_url}, format="json"
        )

        assert resp.status_code == 200
        connector.refresh_from_db()
        assert connector.server_url == new_url
        assert connector.is_verified is False
        assert connector.oauth_access_token == ""
        assert connector.oauth_refresh_token == ""
        assert connector.oauth_token_expires_at is None
        assert connector.oauth_client_id == ""
        assert connector.oauth_client_secret == ""
        assert connector.oauth_server_metadata == {}
        assert connector.oauth_state == ""
        assert connector.oauth_code_verifier == ""

    def test_new_server_receives_no_authorization_from_the_old_one(
        self, auth_client, user, workspace, servers
    ):
        connector = _authorized_connector(user, workspace)
        resp = auth_client.patch(
            _detail(connector), {"server_url": URL_B}, format="json"
        )
        assert resp.status_code == 200

        resp = auth_client.post(f"{_detail(connector)}test/", {}, format="json")

        assert resp.status_code == 502
        to_b = servers.to(HOST_B)
        assert to_b
        for request in to_b:
            assert "authorization" not in request.headers
            assert TOKEN_A not in " ".join(request.headers.values())
        assert servers.to(HOST_A) == []

    def test_next_consent_url_belongs_to_the_new_server(
        self, auth_client, user, workspace, servers
    ):
        connector = _authorized_connector(user, workspace)
        resp = auth_client.patch(
            _detail(connector), {"server_url": URL_B}, format="json"
        )
        assert resp.status_code == 200

        resp = auth_client.post(f"{_detail(connector)}authenticate/", {}, format="json")

        assert resp.status_code == 200
        consent = urlparse(resp.data["authorization_url"])
        assert consent.netloc == HOST_B
        assert parse_qs(consent.query)["client_id"] == [f"client-{HOST_B}"]
        assert servers.to(HOST_A) == []
        connector.refresh_from_db()
        assert connector.oauth_server_metadata["issuer"] == f"https://{HOST_B}"
        assert connector.oauth_client_id == f"client-{HOST_B}"


@pytest.mark.django_db
class TestKeepingTheOrigin:
    @pytest.mark.parametrize(
        "payload",
        [
            {"name": "Docs renamed"},
            {"server_url": f"https://{HOST_A}:443/mcp"},
            {"name": "Docs renamed", "server_url": URL_A},
        ],
    )
    def test_authorization_is_kept(
        self, auth_client, user, workspace, servers, payload
    ):
        connector = _authorized_connector(user, workspace)

        resp = auth_client.patch(_detail(connector), payload, format="json")

        assert resp.status_code == 200
        connector.refresh_from_db()
        assert connector.is_verified is True
        assert connector.oauth_access_token == _encode_token(TOKEN_A)
        assert connector.oauth_client_id == f"client-{HOST_A}"
        assert connector.oauth_server_metadata == _metadata(HOST_A)

        resp = auth_client.post(f"{_detail(connector)}test/", {}, format="json")

        assert resp.status_code == 200
        to_a = servers.to(HOST_A)
        assert to_a
        assert to_a[-1].headers["authorization"] == f"Bearer {TOKEN_A}"


@pytest.mark.django_db
class TestAdminEdit:
    def test_admin_origin_change_drops_authorization(self, user, workspace):
        connector = _authorized_connector(user, workspace)
        connector.server_url = URL_B
        form = SimpleNamespace(
            initial={"server_url": URL_A}, changed_data=["server_url"]
        )

        MCPConnectorAdmin(MCPConnector, admin.site).save_model(
            None, connector, form, True
        )

        connector.refresh_from_db()
        assert connector.server_url == URL_B
        assert connector.is_verified is False
        assert connector.oauth_access_token == ""
        assert connector.oauth_server_metadata == {}

    def test_admin_name_change_keeps_authorization(self, user, workspace):
        connector = _authorized_connector(user, workspace)
        connector.name = "Docs renamed"
        form = SimpleNamespace(initial={"server_url": URL_A}, changed_data=["name"])

        MCPConnectorAdmin(MCPConnector, admin.site).save_model(
            None, connector, form, True
        )

        connector.refresh_from_db()
        assert connector.is_verified is True
        assert connector.oauth_access_token == _encode_token(TOKEN_A)

    def test_admin_origin_change_drops_the_header_value(self, user, workspace):
        connector = _header_connector(user, workspace, "api_key")
        connector.server_url = URL_B
        form = SimpleNamespace(
            initial={"server_url": URL_A}, changed_data=["server_url"]
        )

        MCPConnectorAdmin(MCPConnector, admin.site).save_model(
            None, connector, form, True
        )

        connector.refresh_from_db()
        assert connector.auth_header_value == ""

    def test_admin_origin_change_keeps_a_header_value_given_with_it(
        self, user, workspace
    ):
        connector = _header_connector(user, workspace, "api_key")
        connector.server_url = URL_B
        connector.auth_header_value = encrypt_token("beta-header-secret")
        form = SimpleNamespace(
            initial={"server_url": URL_A},
            changed_data=["server_url", "auth_header_value"],
        )

        MCPConnectorAdmin(MCPConnector, admin.site).save_model(
            None, connector, form, True
        )

        connector.refresh_from_db()
        assert decrypt_token(connector.auth_header_value) == "beta-header-secret"


HEADER_SECRET_A = "alpha-header-secret"


def _header_connector(user, workspace, auth_type):
    return MCPConnector.objects.create(
        organization=user.organization,
        workspace=workspace,
        name="Search",
        server_url=URL_A,
        auth_type=auth_type,
        auth_header_name="X-Api-Key" if auth_type == "api_key" else "",
        auth_header_value=encrypt_token(HEADER_SECRET_A),
        is_verified=True,
        created_by=user,
    )


@pytest.mark.django_db
class TestHeaderCredentialOnOriginChange:
    @pytest.mark.parametrize("auth_type", ["api_key", "bearer"])
    def test_new_origin_gets_no_stored_header_value(
        self, auth_client, user, workspace, servers, auth_type
    ):
        connector = _header_connector(user, workspace, auth_type)

        resp = auth_client.patch(
            _detail(connector), {"server_url": URL_B}, format="json"
        )
        assert resp.status_code == 200
        connector.refresh_from_db()
        assert connector.auth_header_value == ""

        auth_client.post(f"{_detail(connector)}test/", {}, format="json")

        to_b = servers.to(HOST_B)
        assert to_b
        for request in to_b:
            assert HEADER_SECRET_A not in " ".join(request.headers.values())
        assert servers.to(HOST_A) == []

    def test_a_header_value_sent_with_the_new_origin_is_kept(
        self, auth_client, user, workspace, servers
    ):
        connector = _header_connector(user, workspace, "api_key")

        resp = auth_client.patch(
            _detail(connector),
            {"server_url": URL_B, "auth_header_value": "beta-header-secret"},
            format="json",
        )

        assert resp.status_code == 200
        connector.refresh_from_db()
        assert decrypt_token(connector.auth_header_value) == "beta-header-secret"

    def test_same_origin_keeps_the_header_value(
        self, auth_client, user, workspace, servers
    ):
        connector = _header_connector(user, workspace, "api_key")

        resp = auth_client.patch(
            _detail(connector), {"server_url": f"https://{HOST_A}/v2"}, format="json"
        )

        assert resp.status_code == 200
        connector.refresh_from_db()
        assert decrypt_token(connector.auth_header_value) == HEADER_SECRET_A


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        (URL_A, f"https://{HOST_A}/other", True),
        (URL_A, f"https://{HOST_A.upper()}:443/mcp", True),
        (URL_A, f"https://{HOST_A}:8443/mcp", False),
        (URL_A, f"http://{HOST_A}/mcp", False),
        (URL_A, URL_B, False),
        (URL_A, "https://[::1/mcp", False),
    ],
)
def test_same_origin(first, second, expected):
    assert same_origin(first, second) is expected
