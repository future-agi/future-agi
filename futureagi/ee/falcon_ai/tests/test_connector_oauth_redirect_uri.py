"""Tests for HTTPS OAuth redirect_uri generation in Falcon AI MCP connector views."""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from django.test import RequestFactory
from rest_framework.test import APIClient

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
