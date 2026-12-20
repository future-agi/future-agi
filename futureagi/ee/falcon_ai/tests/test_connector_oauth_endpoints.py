"""A connector's OAuth endpoints come from the remote server's metadata. The
authorization endpoint is opened in the user's browser and the token endpoint
receives the code and client secret, so all of them must be https URLs.

All servers, clients and codes here are synthetic.
"""

from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from ee.falcon_ai import oauth_client, outbound
from ee.falcon_ai.models import MCPConnector

SERVER_URL = "https://mcp.example.com/mcp"
AUTH_METADATA_URL = "https://mcp.example.com/.well-known/oauth-authorization-server"
OIDC_METADATA_URL = "https://mcp.example.com/.well-known/openid-configuration"


def _metadata(**overrides):
    metadata = {
        "issuer": "https://auth.example.com",
        "authorization_endpoint": "https://auth.example.com/authorize",
        "token_endpoint": "https://auth.example.com/token",
        "registration_endpoint": "https://auth.example.com/register",
    }
    metadata.update(overrides)
    return {key: value for key, value in metadata.items() if value is not None}


@pytest.fixture
def remote(monkeypatch):
    """Answers the connector's outbound requests in place of the network,
    through the same outbound helpers the OAuth client uses."""
    state = SimpleNamespace(metadata=_metadata(), requests=[])

    def handler(request):
        state.requests.append(str(request.url))
        url = str(request.url)
        if request.method == "GET" and request.url.path == "/mcp":
            return httpx.Response(401)
        if url == AUTH_METADATA_URL:
            return httpx.Response(200, json=state.metadata)
        if url == "https://auth.example.com/register":
            return httpx.Response(201, json={"client_id": "synthetic-client"})
        if url == "https://auth.example.com/token":
            return httpx.Response(
                200,
                json={
                    "access_token": "synthetic-access",
                    "refresh_token": "synthetic-refresh",
                    "expires_in": 3600,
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


BAD_ENDPOINTS = [
    "javascript:alert(document.domain)",
    "data:text/html,<p>synthetic</p>",
    "http://auth.example.com/endpoint",
    "http://127.0.0.1:9000/endpoint",
    "https://user@auth.example.com/endpoint",
    "/relative/endpoint",
    "https:///endpoint",
]


class TestDiscovery:
    def test_https_endpoints_are_accepted(self, remote):
        metadata = oauth_client.discover_oauth_metadata(SERVER_URL)

        authorization_endpoint = metadata["authorization_endpoint"]
        assert authorization_endpoint == "https://auth.example.com/authorize"
        assert metadata["token_endpoint"] == "https://auth.example.com/token"

    @pytest.mark.parametrize(
        "key", ["authorization_endpoint", "token_endpoint", "registration_endpoint"]
    )
    @pytest.mark.parametrize("value", BAD_ENDPOINTS)
    def test_a_disallowed_endpoint_refuses_discovery(self, remote, key, value):
        remote.metadata = _metadata(**{key: value})

        with pytest.raises(RuntimeError) as refused:
            oauth_client.discover_oauth_metadata(SERVER_URL)

        assert key in str(refused.value)
        # The message names the field, never the remote value.
        assert value not in str(refused.value)
        # Refused outright, not retried at the next well-known path.
        assert OIDC_METADATA_URL not in remote.requests

    @pytest.mark.parametrize("key", ["authorization_endpoint", "token_endpoint"])
    def test_a_missing_required_endpoint_refuses_discovery(self, remote, key):
        remote.metadata = _metadata(**{key: None})

        with pytest.raises(RuntimeError) as refused:
            oauth_client.discover_oauth_metadata(SERVER_URL)

        assert key in str(refused.value)

    def test_registration_endpoint_is_optional(self, remote):
        remote.metadata = _metadata(registration_endpoint=None)

        metadata = oauth_client.discover_oauth_metadata(SERVER_URL)

        assert "registration_endpoint" not in metadata


def _connector(metadata, **overrides):
    fields = {
        "name": "Synthetic connector",
        "server_url": SERVER_URL,
        "transport": "streamable_http",
        "oauth_server_metadata": metadata,
        "oauth_client_id": "",
        "oauth_client_secret": "",
        "oauth_code_verifier": "verifier",
        "oauth_state": "",
        "oauth_access_token": "",
        "oauth_refresh_token": oauth_client._encode_token("synthetic-refresh"),
        "oauth_token_expires_at": None,
        "save": lambda **kwargs: None,
        "save_if_target_unchanged": lambda loaded_target, fields, expected=None: True,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


class TestStoredMetadata:
    """Metadata cached on a connector before endpoints were checked."""

    @pytest.mark.parametrize("value", BAD_ENDPOINTS)
    def test_code_exchange_refuses_a_disallowed_token_endpoint(self, remote, value):
        connector = _connector(_metadata(token_endpoint=value))

        with pytest.raises(RuntimeError) as refused:
            oauth_client.exchange_code_for_tokens(
                connector, "synthetic-code", "https://app.example.com/callback/"
            )

        assert "token_endpoint" in str(refused.value)
        assert remote.requests == []

    @pytest.mark.parametrize("value", BAD_ENDPOINTS)
    def test_refresh_refuses_a_disallowed_token_endpoint(self, remote, value):
        connector = _connector(_metadata(token_endpoint=value))

        with pytest.raises(RuntimeError):
            oauth_client.refresh_access_token(connector)

        assert remote.requests == []

    def test_code_exchange_with_an_https_token_endpoint_works(self, remote):
        connector = _connector(_metadata())

        token_data = oauth_client.exchange_code_for_tokens(
            connector, "synthetic-code", "https://app.example.com/callback/"
        )

        assert token_data["access_token"] == "synthetic-access"
        assert remote.requests == ["https://auth.example.com/token"]

    def test_disallowed_cached_metadata_is_discovered_again(self, remote):
        connector = _connector(
            _metadata(authorization_endpoint="javascript:alert(document.domain)")
        )

        url = oauth_client.build_authorization_url(
            connector, "https://app.example.com/callback/"
        )

        assert url.startswith("https://auth.example.com/authorize?")
        assert AUTH_METADATA_URL in remote.requests
        assert {
            k: v
            for k, v in connector.oauth_server_metadata.items()
            if k != "_registered_redirect_uri"
        } == remote.metadata

    def test_first_discovery_keeps_the_client_the_owner_entered(self, remote):
        connector = _connector(None, oauth_client_id="owner-entered-client")

        url = oauth_client.build_authorization_url(
            connector, "https://app.example.com/callback/"
        )

        assert connector.oauth_client_id == "owner-entered-client"
        assert "client_id=owner-entered-client" in url
        assert "https://auth.example.com/register" not in remote.requests

    def test_a_moved_authorization_server_registers_a_new_client(self, remote):
        connector = _connector(
            _metadata(
                issuer="https://old-auth.example.com",
                authorization_endpoint="javascript:alert(document.domain)",
            ),
            oauth_client_id="old-server-client",
        )

        url = oauth_client.build_authorization_url(
            connector, "https://app.example.com/callback/"
        )

        assert connector.oauth_client_id == "synthetic-client"
        assert "client_id=synthetic-client" in url
        assert "https://auth.example.com/register" in remote.requests

    def test_registration_refuses_a_disallowed_endpoint(self, remote):
        with pytest.raises(RuntimeError) as refused:
            oauth_client.register_client(
                _metadata(registration_endpoint="http://auth.example.com/register"),
                "https://app.example.com/callback/",
            )

        assert "registration_endpoint" in str(refused.value)
        assert remote.requests == []


@pytest.mark.django_db
class TestAuthenticateView:
    def _connector(self, user, workspace, *, server_url=SERVER_URL, auth_type="oauth"):
        return MCPConnector.objects.create(
            organization=user.organization,
            workspace=workspace,
            name="Synthetic OAuth connector",
            server_url=server_url,
            auth_type=auth_type,
            created_by=user,
        )

    def _authenticate(self, auth_client, connector):
        return auth_client.post(
            f"/falcon-ai/mcp-connectors/{connector.id}/authenticate/",
            {},
            format="json",
        )

    def test_401_auto_detection_does_not_log_query_key(
        self, auth_client, user, workspace, remote, monkeypatch
    ):
        url = f"{SERVER_URL}?api_key=dummy-query-key"
        connector = self._connector(user, workspace, server_url=url, auth_type="none")
        log = Mock()
        monkeypatch.setattr("ee.falcon_ai.views_connectors.logger", log)
        monkeypatch.setattr(
            outbound,
            "pinned_client",
            lambda timeout, **kwargs: outbound.client(timeout),
        )
        monkeypatch.setattr(
            "ee.falcon_ai.views_connectors.check_connector_call_address",
            lambda _url: None,
        )

        response = self._authenticate(auth_client, connector)

        assert remote.requests[0] == url
        assert response.status_code == 200
        assert response.json()["auth_type"] == "oauth"
        log.info.assert_called_once_with(
            "oauth_auto_detected", connector=connector.name
        )

    def test_https_metadata_returns_the_authorization_url(
        self, auth_client, user, workspace, remote
    ):
        connector = self._connector(user, workspace)

        response = self._authenticate(auth_client, connector)

        assert response.status_code == 200, response.content
        assert response.json()["authorization_url"].startswith(
            "https://auth.example.com/authorize?"
        )

    @pytest.mark.parametrize(
        "key, value",
        [
            ("authorization_endpoint", "javascript:alert(document.domain)"),
            ("authorization_endpoint", "http://auth.example.com/authorize"),
            ("token_endpoint", "javascript:alert(document.domain)"),
            ("token_endpoint", "http://auth.example.com/token"),
        ],
    )
    def test_disallowed_metadata_refuses_setup(
        self, auth_client, user, workspace, remote, key, value
    ):
        connector = self._connector(user, workspace)
        remote.metadata = _metadata(**{key: value})

        response = self._authenticate(auth_client, connector)

        assert response.status_code == 502
        body = response.content.decode()
        assert key in body
        assert value not in body
        assert "authorization_url" not in response.json()
        connector.refresh_from_db()
        assert not connector.oauth_server_metadata
