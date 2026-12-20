"""OAuth metadata discovery strips userinfo from server URLs before making
requests, formatting error messages, or emitting log lines.

All URLs and credentials in this module are synthetic.
"""

from unittest.mock import Mock

import httpx
import pytest

from ee.falcon_ai import oauth_client, outbound, views_connectors
from ee.falcon_ai.models import MCPConnector

WELL_KNOWN_PATHS = (
    "/.well-known/oauth-authorization-server",
    "/.well-known/openid-configuration",
)


def _valid_metadata() -> dict:
    return {
        "issuer": "https://auth.example.com",
        "authorization_endpoint": "https://auth.example.com/authorize",
        "token_endpoint": "https://auth.example.com/token",
        "registration_endpoint": "https://auth.example.com/register",
    }


def _stub_client(monkeypatch, handler):
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        outbound,
        "client",
        lambda timeout: httpx.Client(transport=transport),
    )


@pytest.mark.parametrize(
    ("server_url", "expected_origin"),
    [
        ("https://alice:s3cr3t@mcp.example.com/mcp", "https://mcp.example.com"),
        (
            "https://alice:p@ss:w0rd@mcp.example.com:8443/mcp?api_key=tok#frag",
            "https://mcp.example.com:8443",
        ),
        ("https://alice@mcp.example.com/mcp", "https://mcp.example.com"),
        ("https://:s3cr3t@mcp.example.com/mcp", "https://mcp.example.com"),
        (
            "https://alice:s3cr3t@[2001:db8::1]:8443/mcp",
            "https://[2001:db8::1]:8443",
        ),
        (
            "https://alice%40corp:s3cr3t%21@mcp.example.com/mcp",
            "https://mcp.example.com",
        ),
        ("https://mcp.example.com:8443/mcp/", "https://mcp.example.com:8443"),
    ],
)
def test_origin_strips_userinfo_across_url_shapes(server_url, expected_origin):
    assert oauth_client._origin_without_userinfo(server_url) == expected_origin


@pytest.mark.parametrize(
    ("server_url", "expected_origin", "forbidden"),
    [
        (
            "https://alice:s3cr3t@mcp.example.com/mcp",
            "https://mcp.example.com",
            ("alice", "s3cr3t", "@"),
        ),
        (
            "https://alice:p@ss:w0rd@mcp.example.com:8443/mcp",
            "https://mcp.example.com:8443",
            ("alice", "p@ss", "w0rd", "@"),
        ),
        (
            "https://alice@mcp.example.com/mcp",
            "https://mcp.example.com",
            ("alice", "@"),
        ),
        (
            "https://:s3cr3t@mcp.example.com/mcp",
            "https://mcp.example.com",
            ("s3cr3t", "@"),
        ),
        (
            "https://alice:s3cr3t@[2001:db8::1]:8443/mcp",
            "https://[2001:db8::1]:8443",
            ("alice", "s3cr3t", "@"),
        ),
    ],
)
def test_not_found_error_and_requests_omit_userinfo(
    monkeypatch, server_url, expected_origin, forbidden
):
    seen_requests: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append((str(request.url), request.headers.get("authorization")))
        return httpx.Response(404)

    _stub_client(monkeypatch, handler)
    log = Mock()
    monkeypatch.setattr(oauth_client, "logger", log)

    with pytest.raises(RuntimeError) as caught:
        oauth_client.discover_oauth_metadata(server_url)

    message = str(caught.value)
    assert message == (
        f"Could not discover OAuth metadata from {expected_origin}: not found"
    )
    assert seen_requests == [
        (expected_origin + path, None) for path in WELL_KNOWN_PATHS
    ]
    for marker in forbidden:
        assert marker not in message
        assert marker not in str(log.mock_calls)


def test_attempt_failure_logs_and_error_omit_userinfo(monkeypatch):
    server_url = "https://alice:s3cr3t@mcp.example.com:8443/mcp"
    expected_origin = "https://mcp.example.com:8443"

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(
            f"connection failed to {server_url} via {request.url}",
            request=request,
        )

    _stub_client(monkeypatch, handler)
    log = Mock()
    monkeypatch.setattr(oauth_client, "logger", log)

    with pytest.raises(RuntimeError) as caught:
        oauth_client.discover_oauth_metadata(server_url)

    message = str(caught.value)
    assert message == (
        f"Could not discover OAuth metadata from {expected_origin}: "
        "Could not reach the MCP server."
    )
    assert [(call.args[0], call.kwargs) for call in log.debug.call_args_list] == [
        (
            "oauth_metadata_attempt_failed",
            {
                "url": expected_origin + path,
                "error": "Could not reach the MCP server.",
            },
        )
        for path in WELL_KNOWN_PATHS
    ]
    for marker in ("alice", "s3cr3t", "@"):
        assert marker not in message
        assert marker not in str(log.mock_calls)


def test_successful_discovery_log_and_requests_omit_userinfo(monkeypatch):
    server_url = "https://alice:s3cr3t@mcp.example.com/mcp"
    expected_url = "https://mcp.example.com/.well-known/oauth-authorization-server"
    seen_requests: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append((str(request.url), request.headers.get("authorization")))
        if str(request.url) == expected_url:
            return httpx.Response(200, json=_valid_metadata())
        return httpx.Response(404)

    _stub_client(monkeypatch, handler)
    log = Mock()
    monkeypatch.setattr(oauth_client, "logger", log)

    metadata = oauth_client.discover_oauth_metadata(server_url)

    assert metadata["issuer"] == "https://auth.example.com"
    assert seen_requests == [(expected_url, None)]
    log.info.assert_called_once_with(
        "oauth_metadata_discovered",
        url=expected_url,
        issuer="https://auth.example.com",
    )
    for marker in ("alice", "s3cr3t", "@"):
        assert marker not in str(log.mock_calls)


@pytest.mark.parametrize(
    "server_url",
    [
        "alice:s3cr3t@mcp.example.com/mcp",
        "https://alice:s3cr3t/mcp",
        "https://alice:s3cr3t@",
        "https://alice:s3cr3t@:8443/mcp",
        "https://alice:s3cr3t\\mcp.example.com/mcp",
        "https://[alice:s3cr3t]/mcp",
        "https://[alice:s3cr3t]@mcp.example.com/mcp",
        "https://alice:s3cr3t@[bad/mcp",
    ],
)
def test_invalid_server_url_never_echoes_credentials(monkeypatch, server_url):
    requests_made: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_made.append(str(request.url))
        return httpx.Response(404)

    _stub_client(monkeypatch, handler)
    log = Mock()
    monkeypatch.setattr(oauth_client, "logger", log)

    with pytest.raises(RuntimeError) as caught:
        oauth_client.discover_oauth_metadata(server_url)

    message = str(caught.value)
    assert message == "Could not discover OAuth metadata: invalid server URL"
    assert requests_made == []
    for marker in ("alice", "s3cr3t"):
        assert marker not in message
        assert marker not in str(log.mock_calls)


@pytest.mark.django_db
class TestAuthenticateViewOAuthDiscoveryRedaction:
    def _connector(self, user, workspace, server_url):
        return MCPConnector.objects.create(
            organization=user.organization,
            workspace=workspace,
            name="Synthetic OAuth connector",
            server_url=server_url,
            auth_type="oauth",
            created_by=user,
        )

    @pytest.mark.parametrize("failure_kind", ["connect_error", "not_found"])
    def test_authenticate_error_and_logs_omit_userinfo(
        self, auth_client, user, workspace, monkeypatch, failure_kind
    ):
        server_url = "https://alice:s3cr3t@mcp.example.com:8443/mcp"
        connector = self._connector(user, workspace, server_url)
        requested_urls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requested_urls.append(str(request.url))
            if failure_kind == "connect_error":
                raise httpx.ConnectError(
                    f"dial failed for {server_url}", request=request
                )
            return httpx.Response(404)

        _stub_client(monkeypatch, handler)
        oauth_log = Mock()
        view_log = Mock()
        monkeypatch.setattr(oauth_client, "logger", oauth_log)
        monkeypatch.setattr(views_connectors, "logger", view_log)

        response = auth_client.post(
            f"/falcon-ai/mcp-connectors/{connector.id}/authenticate/",
            {},
            format="json",
        )

        assert response.status_code == 502
        body = response.content.decode()
        assert "OAuth setup failed" in body
        assert any(
            url.startswith("https://mcp.example.com:8443/") for url in requested_urls
        )
        if failure_kind == "connect_error":
            assert "https://mcp.example.com:8443" in str(oauth_log.mock_calls)
        for marker in ("alice", "s3cr3t", "@"):
            assert marker not in body
            assert all(marker not in url for url in requested_urls)
            assert marker not in str(oauth_log.mock_calls)
            assert marker not in str(view_log.mock_calls)
