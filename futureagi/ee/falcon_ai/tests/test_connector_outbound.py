"""MCP connectors reach only public addresses, and say so without echoing the
remote side."""

import socket
from types import SimpleNamespace

import pytest

from ee.falcon_ai import outbound
from ee.falcon_ai.mcp_proxy import AttemptRefused, MCPConnectorProxy
from ee.falcon_ai.models import MCPConnector
from tfc.utils import ssrf_guard

LIST_URL = "/falcon-ai/mcp-connectors/"
PUBLIC_IP = "93.184.216.34"


@pytest.fixture
def dns(monkeypatch):
    table = {}

    def getaddrinfo(host, port, *args, **kwargs):
        if host not in table:
            raise socket.gaierror(socket.EAI_NONAME, "not known")
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 0))
            for ip in table[host]
        ]

    monkeypatch.setattr(ssrf_guard.socket, "getaddrinfo", getaddrinfo)
    return table


@pytest.fixture
def no_opt_in(monkeypatch):
    monkeypatch.delenv(outbound.ALLOW_PRIVATE_ENV, raising=False)


def _create(auth_client, **overrides):
    body = {"name": "Docs", "server_url": "https://mcp.example.com/mcp"}
    body.update(overrides)
    return auth_client.post(LIST_URL, body, format="json")


@pytest.mark.django_db
class TestSavingAConnector:
    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1:8000/mcp",
            "http://[::1]/mcp",
            "http://10.0.0.5/mcp",
            "http://192.168.1.20/mcp",
            "http://169.254.169.254/mcp",
            "http://localhost/mcp",
            "http://backend.default.svc.cluster.local/mcp",
            "http://db.internal/mcp",
            "http://redis/mcp",
        ],
    )
    def test_create_refuses_non_public_urls(self, auth_client, dns, no_opt_in, url):
        resp = _create(auth_client, server_url=url)
        assert resp.status_code == 400
        assert not MCPConnector.objects.filter(name="Docs").exists()

    def test_create_refuses_a_name_resolving_inside(self, auth_client, dns, no_opt_in):
        dns["mcp.example.com"] = ["10.9.8.7"]
        resp = _create(auth_client)
        assert resp.status_code == 400

    def test_create_accepts_a_public_url(self, auth_client, dns, no_opt_in):
        dns["mcp.example.com"] = [PUBLIC_IP]
        resp = _create(auth_client)
        assert resp.status_code == 201

    @pytest.mark.parametrize(
        "header",
        [
            "Host",
            "Metadata-Flavor",
            "metadata-flavor",
            "X-Google-Metadata-Request",
            "Transfer-Encoding",
            "Connection",
            "Proxy-Authorization",
            "X-Forwarded-For",
            "Mcp-Session-Id",
            "Bad Header",
        ],
    )
    def test_create_refuses_platform_reserved_header_names(
        self, auth_client, dns, no_opt_in, header
    ):
        dns["mcp.example.com"] = [PUBLIC_IP]
        resp = _create(
            auth_client,
            auth_type="api_key",
            auth_header_name=header,
            auth_header_value="value",
        )
        assert resp.status_code == 400

    def test_create_accepts_ordinary_credential_headers(
        self, auth_client, dns, no_opt_in
    ):
        dns["mcp.example.com"] = [PUBLIC_IP]
        resp = _create(
            auth_client,
            auth_type="api_key",
            auth_header_name="X-API-Key",
            auth_header_value="value",
        )
        assert resp.status_code == 201

    def test_update_refuses_a_non_public_url_and_reserved_header(
        self, auth_client, user, workspace, dns, no_opt_in
    ):
        connector = MCPConnector.objects.create(
            organization=user.organization,
            workspace=workspace,
            name="Docs",
            server_url="https://mcp.example.com/mcp",
            created_by=user,
        )
        url = f"{LIST_URL}{connector.id}/"

        resp = auth_client.patch(
            url, {"server_url": "http://169.254.169.254/"}, format="json"
        )
        assert resp.status_code == 400
        resp = auth_client.patch(url, {"auth_header_name": "Host"}, format="json")
        assert resp.status_code == 400

        connector.refresh_from_db()
        assert connector.server_url == "https://mcp.example.com/mcp"
        assert connector.auth_header_name == "Authorization"

    def test_create_reuses_the_name_of_a_deleted_connector(
        self, auth_client, dns, no_opt_in
    ):
        dns["mcp.example.com"] = [PUBLIC_IP]
        first = _create(auth_client)
        assert first.status_code == 201
        old_id = first.data["result"]["id"]
        MCPConnector.objects.filter(id=old_id).update(
            enabled_tool_names=["search_docs"]
        )
        assert auth_client.delete(f"{LIST_URL}{old_id}/").status_code == 204

        second = _create(auth_client)

        assert second.status_code == 201
        result = second.data["result"]
        assert result["id"] != old_id
        assert result["name"] == "Docs"
        assert result["enabled_tool_names"] == []
        old = MCPConnector.all_objects.get(id=old_id)
        assert old.deleted is True
        assert old.name != "Docs"
        assert _create(auth_client).status_code == 409

    def test_operator_opt_in_allows_private_but_not_link_local(
        self, auth_client, dns, monkeypatch
    ):
        monkeypatch.setenv(outbound.ALLOW_PRIVATE_ENV, "true")
        assert _create(auth_client, server_url="http://10.0.0.5/mcp").status_code == 201
        assert (
            _create(
                auth_client, name="Other", server_url="http://169.254.169.254/mcp"
            ).status_code
            == 400
        )


@pytest.mark.django_db
class TestCallingAConnector:
    def _connector(self, user, workspace, server_url):
        return MCPConnector.objects.create(
            organization=user.organization,
            workspace=workspace,
            name="Saved",
            server_url=server_url,
            created_by=user,
        )

    def test_discover_refuses_a_saved_url_that_now_resolves_inside(
        self, auth_client, user, workspace, dns, no_opt_in
    ):
        # Saved earlier (or resolving differently now): the request is checked
        # again when the connection is made.
        connector = self._connector(user, workspace, "https://mcp.example.com/mcp")
        dns["mcp.example.com"] = ["10.1.1.1"]

        resp = auth_client.post(
            f"{LIST_URL}{connector.id}/discover/", {}, format="json"
        )

        assert resp.status_code == 502
        assert outbound.URL_NOT_ALLOWED in resp.content.decode()
        connector.refresh_from_db()
        assert connector.last_error == outbound.URL_NOT_ALLOWED

    def test_test_endpoint_refuses_a_link_local_saved_url(
        self, auth_client, user, workspace, dns, no_opt_in
    ):
        connector = self._connector(user, workspace, "http://169.254.169.254/mcp")

        resp = auth_client.post(f"{LIST_URL}{connector.id}/test/", {}, format="json")

        assert resp.status_code == 502
        assert outbound.URL_NOT_ALLOWED in resp.content.decode()

    def test_reserved_header_on_a_saved_connector_is_never_sent(self, monkeypatch):
        monkeypatch.setattr(
            "ee.falcon_ai.mcp_proxy.decrypt_token", lambda value: "credential"
        )
        saved = SimpleNamespace(
            name="Saved",
            auth_type="api_key",
            auth_header_name="Metadata-Flavor",
            auth_header_value="ciphertext",
        )
        with pytest.raises(AttemptRefused) as exc:
            MCPConnectorProxy()._build_headers(saved)
        assert "re-save" in str(exc.value).lower()

        saved.auth_header_name = "X-API-Key"
        assert MCPConnectorProxy()._build_headers(saved)["X-API-Key"] == "credential"


class TestFailureMessages:
    def test_remote_text_is_not_echoed(self):
        import httpx

        request = httpx.Request("POST", "https://mcp.example.com/mcp")
        response = httpx.Response(500, request=request, text="remote body text")
        error = httpx.HTTPStatusError(
            "remote body text", request=request, response=response
        )

        message = outbound.failure_message(error)

        assert message == "The MCP server answered with HTTP 500."
        assert "remote body text" not in outbound.failure_message(
            ValueError("remote body text")
        )
        assert (
            outbound.failure_message(ssrf_guard.SsrfBlocked("x"))
            == outbound.URL_NOT_ALLOWED
        )
        assert (
            outbound.failure_message(outbound.ResponseTooLarge())
            == outbound.RESPONSE_TOO_LARGE
        )
