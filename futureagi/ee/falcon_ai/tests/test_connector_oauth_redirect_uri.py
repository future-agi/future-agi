"""Tests for HTTPS OAuth redirect_uri generation in Falcon AI MCP connector views."""

from __future__ import annotations

import uuid
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from django.test import RequestFactory
from rest_framework.test import APIClient

from ee.falcon_ai import oauth_client
from ee.falcon_ai.credentials import decrypt_falcon_token
from ee.falcon_ai.models import MCPConnector
from ee.falcon_ai.views_connectors import (
    _oauth_redirect_uri,
    oauth_browser_cookie_name,
)


def test_oauth_redirect_uri_upgrades_http_to_https_when_base_url_host_matches(settings):
    settings.BASE_URL = "https://api.example.test"
    connector_id = uuid.uuid4()
    request = RequestFactory().post(
        f"/falcon-ai/mcp-connectors/{connector_id}/authenticate/",
        HTTP_HOST="api.example.test",
    )

    uri = _oauth_redirect_uri(request, connector_id)

    expected = (
        f"https://api.example.test/falcon-ai/mcp-connectors/{connector_id}"
        "/oauth/callback/"
    )
    assert uri == expected


def test_oauth_redirect_uri_strips_default_http_port_when_upgrading_to_https(settings):
    settings.BASE_URL = "https://api.example.test"
    connector_id = uuid.uuid4()
    request = RequestFactory().post(
        f"/falcon-ai/mcp-connectors/{connector_id}/authenticate/",
        HTTP_HOST="api.example.test:80",
    )

    uri = _oauth_redirect_uri(request, connector_id)

    expected = (
        f"https://api.example.test/falcon-ai/mcp-connectors/{connector_id}"
        "/oauth/callback/"
    )
    assert uri == expected


def test_oauth_redirect_uri_uses_base_url_netloc_for_explicit_and_non_default_ports(
    settings,
):
    connector_id = uuid.uuid4()
    suffix = f"/falcon-ai/mcp-connectors/{connector_id}/oauth/callback/"

    settings.BASE_URL = "https://api.example.test"
    internal_port_request = RequestFactory().post(
        f"/falcon-ai/mcp-connectors/{connector_id}/authenticate/",
        HTTP_HOST="api.example.test:8080",
    )
    assert (
        _oauth_redirect_uri(internal_port_request, connector_id)
        == f"https://api.example.test{suffix}"
    )

    settings.BASE_URL = "https://api.example.test:8443"
    default_host_request = RequestFactory().post(
        f"/falcon-ai/mcp-connectors/{connector_id}/authenticate/",
        HTTP_HOST="api.example.test",
    )
    assert (
        _oauth_redirect_uri(default_host_request, connector_id)
        == f"https://api.example.test:8443{suffix}"
    )

    mismatched_port_request = RequestFactory().post(
        f"/falcon-ai/mcp-connectors/{connector_id}/authenticate/",
        HTTP_HOST="api.example.test:8080",
    )
    assert (
        _oauth_redirect_uri(mismatched_port_request, connector_id)
        == f"https://api.example.test:8443{suffix}"
    )


def test_oauth_redirect_uri_keeps_http_for_plain_http_base_url_or_other_host(settings):
    connector_id = uuid.uuid4()
    settings.BASE_URL = "http://localhost:8000"
    local_request = RequestFactory().post(
        f"/falcon-ai/mcp-connectors/{connector_id}/authenticate/",
        HTTP_HOST="localhost:8000",
    )
    assert _oauth_redirect_uri(local_request, connector_id).startswith(
        "http://localhost:8000/"
    )

    settings.BASE_URL = "https://api.example.test"
    other_request = RequestFactory().post(
        f"/falcon-ai/mcp-connectors/{connector_id}/authenticate/",
        HTTP_HOST="other.example.test",
    )
    assert _oauth_redirect_uri(other_request, connector_id).startswith(
        "http://other.example.test/"
    )


@pytest.mark.django_db
def test_connector_authenticate_and_callback_use_https_redirect_uri_matching_base_url(
    auth_client, user, workspace, settings
):
    settings.BASE_URL = "https://api.example.test"
    connector = MCPConnector.objects.create(
        organization=user.organization,
        workspace=workspace,
        name="tls-redirect-connector",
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
    expected_redirect = (
        f"https://api.example.test/falcon-ai/mcp-connectors/{connector.id}"
        "/oauth/callback/"
    )
    seen_start_uris: list[str] = []
    seen_callback_uris: list[str] = []

    def _fake_build_url(conn, redirect_uri):
        seen_start_uris.append(redirect_uri)
        conn.oauth_state = "u.tls-state-token-123"
        conn.oauth_code_verifier = "verifier-123"
        conn.save(
            update_fields=["oauth_state", "oauth_code_verifier", "oauth_initiated_by"]
        )
        return f"https://auth.example.com/authorize?state={conn.oauth_state}"

    def _fake_exchange(conn, code, redirect_uri):
        seen_callback_uris.append(redirect_uri)
        conn.is_verified = True
        conn.oauth_state = ""
        conn.save(update_fields=["is_verified", "oauth_state"])
        return {"access_token": "tok"}

    with patch(
        "ee.falcon_ai.oauth_client.build_authorization_url",
        side_effect=_fake_build_url,
    ):
        start_resp = auth_client.post(
            f"/falcon-ai/mcp-connectors/{connector.id}/authenticate/",
            HTTP_HOST="api.example.test",
        )
    assert start_resp.status_code == 200, start_resp.content
    assert seen_start_uris == [expected_redirect]

    connector.refresh_from_db()
    cookie_name = oauth_browser_cookie_name()
    cb_client = APIClient()
    cb_client.cookies[cookie_name] = start_resp.cookies[cookie_name].value

    with patch(
        "ee.falcon_ai.oauth_client.exchange_code_for_tokens",
        side_effect=_fake_exchange,
    ):
        cb_resp = cb_client.get(
            f"/falcon-ai/mcp-connectors/{connector.id}/oauth/callback/",
            {"code": "auth-code", "state": connector.oauth_state},
            HTTP_HOST="api.example.test",
        )

    assert cb_resp.status_code == 200, cb_resp.content
    assert seen_callback_uris == [expected_redirect]


@pytest.mark.django_db
def test_dcr_re_registers_when_redirect_uri_changes_from_http_to_https(user, workspace):
    metadata = {
        "issuer": "https://auth.example.com",
        "authorization_endpoint": "https://auth.example.com/authorize",
        "token_endpoint": "https://auth.example.com/token",
        "registration_endpoint": "https://auth.example.com/register",
    }
    connector = MCPConnector.objects.create(
        organization=user.organization,
        workspace=workspace,
        name="dcr-redirect-change-connector",
        server_url="https://mcp.example.com/mcp",
        auth_type="oauth",
        oauth_client_id="",
        oauth_server_metadata=dict(metadata),
        created_by=user,
    )
    http_uri = (
        f"http://api.example.test/falcon-ai/mcp-connectors/{connector.id}"
        "/oauth/callback/"
    )
    https_uri = (
        f"https://api.example.test/falcon-ai/mcp-connectors/{connector.id}"
        "/oauth/callback/"
    )
    registered_calls: list[str] = []

    def _fake_register(meta, redirect_uri):
        registered_calls.append(redirect_uri)
        scheme = urlsplit(redirect_uri).scheme
        return {
            "client_id": f"dcr-client-{scheme}-{len(registered_calls)}",
            "client_secret": f"secret-{scheme}-{len(registered_calls)}",
        }

    with (
        patch.object(oauth_client, "require_persistent_key"),
        patch.object(oauth_client, "register_client", side_effect=_fake_register),
    ):
        first_url = oauth_client.build_authorization_url(connector, http_uri)
        connector.refresh_from_db()
        assert connector.oauth_client_id == "dcr-client-http-1"
        assert (
            connector.oauth_server_metadata[oauth_client.REGISTERED_REDIRECT_URI_KEY]
            == http_uri
        )
        assert registered_calls == [http_uri]
        assert parse_qs(urlsplit(first_url).query)["client_id"] == ["dcr-client-http-1"]

        # Same redirect_uri reuses the cached DCR client without re-registering.
        second_url = oauth_client.build_authorization_url(connector, http_uri)
        assert registered_calls == [http_uri]
        assert parse_qs(urlsplit(second_url).query)["client_id"] == [
            "dcr-client-http-1"
        ]

        # Upgrading redirect_uri from http:// to https:// triggers DCR re-registration.
        third_url = oauth_client.build_authorization_url(connector, https_uri)
        connector.refresh_from_db()
        assert registered_calls == [http_uri, https_uri]
        assert connector.oauth_client_id == "dcr-client-https-2"
        assert (
            connector.oauth_server_metadata[oauth_client.REGISTERED_REDIRECT_URI_KEY]
            == https_uri
        )
        assert connector.oauth_access_token == ""
        assert connector.is_verified is False
        third_params = parse_qs(urlsplit(third_url).query)
        assert third_params["client_id"] == ["dcr-client-https-2"]
        assert third_params["redirect_uri"] == [https_uri]


@pytest.mark.django_db
def test_static_owner_client_id_is_not_re_registered_on_redirect_uri_change(
    user, workspace
):
    connector = MCPConnector.objects.create(
        organization=user.organization,
        workspace=workspace,
        name="static-client-connector",
        server_url="https://mcp.example.com/mcp",
        auth_type="oauth",
        oauth_client_id="owner-static-client",
        oauth_server_metadata={
            "issuer": "https://auth.example.com",
            "authorization_endpoint": "https://auth.example.com/authorize",
            "token_endpoint": "https://auth.example.com/token",
            "registration_endpoint": "https://auth.example.com/register",
        },
        created_by=user,
    )
    https_uri = (
        f"https://api.example.test/falcon-ai/mcp-connectors/{connector.id}"
        "/oauth/callback/"
    )

    with (
        patch.object(oauth_client, "require_persistent_key"),
        patch.object(oauth_client, "register_client") as mock_register,
    ):
        auth_url = oauth_client.build_authorization_url(connector, https_uri)

    mock_register.assert_not_called()
    connector.refresh_from_db()
    assert connector.oauth_client_id == "owner-static-client"
    assert (
        oauth_client.REGISTERED_REDIRECT_URI_KEY not in connector.oauth_server_metadata
    )
    params = parse_qs(urlsplit(auth_url).query)
    assert params["client_id"] == ["owner-static-client"]
    assert params["redirect_uri"] == [https_uri]



@pytest.mark.django_db
def test_failed_re_registration_keeps_the_client_grant_and_verified_state(
    user, workspace
):
    registered_uri = "http://api.example.test/falcon-ai/old/oauth/callback/"
    https_uri = "https://api.example.test/falcon-ai/new/oauth/callback/"
    connector = MCPConnector.objects.create(
        organization=user.organization,
        workspace=workspace,
        name="dcr-failed-refresh-connector",
        server_url="https://mcp.example.com/mcp",
        auth_type="oauth",
        oauth_client_id="dcr-client-http",
        oauth_client_secret=oauth_client._encode_token("dcr-secret"),
        oauth_access_token=oauth_client._encode_token("access-value"),
        oauth_server_metadata={
            "issuer": "https://auth.example.com",
            "authorization_endpoint": "https://auth.example.com/authorize",
            "token_endpoint": "https://auth.example.com/token",
            "registration_endpoint": "https://auth.example.com/register",
            oauth_client.REGISTERED_REDIRECT_URI_KEY: registered_uri,
        },
        is_verified=True,
        created_by=user,
    )

    with (
        patch.object(oauth_client, "require_persistent_key"),
        patch.object(
            oauth_client,
            "register_client",
            side_effect=RuntimeError("registration unavailable"),
        ) as mock_register,
    ):
        auth_url = oauth_client.build_authorization_url(connector, https_uri)

    mock_register.assert_called_once()
    connector.refresh_from_db()
    assert connector.oauth_client_id == "dcr-client-http"
    assert decrypt_falcon_token(connector.oauth_client_secret) == "dcr-secret"
    assert decrypt_falcon_token(connector.oauth_access_token) == "access-value"
    assert connector.is_verified is True
    assert (
        connector.oauth_server_metadata[oauth_client.REGISTERED_REDIRECT_URI_KEY]
        == registered_uri
    )
    params = parse_qs(urlsplit(auth_url).query)
    assert params["client_id"] == ["dcr-client-http"]
    assert params["redirect_uri"] == [https_uri]
