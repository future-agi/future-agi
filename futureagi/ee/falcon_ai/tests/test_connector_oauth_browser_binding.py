"""Tests for browser-binding cookie on Falcon AI MCP connector OAuth callbacks."""

from unittest.mock import patch

import pytest
from rest_framework.test import APIClient

from ee.falcon_ai.models import MCPConnector
from ee.falcon_ai.views_connectors import (
    OAUTH_BROWSER_MISMATCH_MESSAGE,
    oauth_browser_cookie_name,
)


def _create_connector(user, workspace):
    return MCPConnector.objects.create(
        organization=user.organization,
        workspace=workspace,
        name="binding-test-connector",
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


def _start_flow(auth_client, connector):
    def _fake_build_url(conn, redirect_uri):
        conn.oauth_state = "u.bound-state-token-123"
        conn.oauth_code_verifier = "verifier-123"
        conn.save(
            update_fields=["oauth_state", "oauth_code_verifier", "oauth_initiated_by"]
        )
        return f"https://auth.example.com/authorize?state={conn.oauth_state}"

    with patch(
        "ee.falcon_ai.oauth_client.build_authorization_url",
        side_effect=_fake_build_url,
    ):
        resp = auth_client.post(
            f"/falcon-ai/mcp-connectors/{connector.id}/authenticate/",
        )
    assert resp.status_code == 200, resp.content
    connector.refresh_from_db()
    return resp


@pytest.mark.django_db
class TestMCPConnectorOAuthBrowserBinding:
    def test_start_sets_httponly_binding_cookie_not_leaked_in_response(
        self, auth_client, user, workspace
    ):
        connector = _create_connector(user, workspace)
        resp = _start_flow(auth_client, connector)

        cookie_name = oauth_browser_cookie_name()
        assert cookie_name in resp.cookies
        cookie = resp.cookies[cookie_name]
        assert cookie["httponly"]
        assert cookie["samesite"] == "Lax"
        assert cookie.value
        assert cookie.value not in resp.json()["authorization_url"]
        assert cookie.value not in str(resp.json())

    def test_callback_without_or_wrong_binding_cookie_is_refused_and_stores_no_tokens(
        self, auth_client, user, workspace
    ):
        connector = _create_connector(user, workspace)
        start_resp = _start_flow(auth_client, connector)
        cookie_name = oauth_browser_cookie_name()
        callback_url = f"/falcon-ai/mcp-connectors/{connector.id}/oauth/callback/"

        with patch(
            "ee.falcon_ai.oauth_client.exchange_code_for_tokens"
        ) as mock_exchange:
            no_cookie_resp = APIClient().get(
                callback_url,
                {"code": "auth-code", "state": connector.oauth_state},
            )
            wrong_cookie_client = APIClient()
            wrong_cookie_client.cookies[cookie_name] = "w" * 43
            wrong_cookie_resp = wrong_cookie_client.get(
                callback_url,
                {"code": "auth-code", "state": connector.oauth_state},
            )

        assert no_cookie_resp.status_code == 400
        assert OAUTH_BROWSER_MISMATCH_MESSAGE in no_cookie_resp.content.decode()
        assert wrong_cookie_resp.status_code == 400
        assert OAUTH_BROWSER_MISMATCH_MESSAGE in wrong_cookie_resp.content.decode()
        mock_exchange.assert_not_called()
        connector.refresh_from_db()
        assert connector.is_verified is False
        assert connector.oauth_state == "u.bound-state-token-123"
        assert start_resp.cookies[cookie_name].value != "w" * 43

    def test_starting_browser_completes_flow_and_used_state_cannot_be_replayed(
        self, auth_client, user, workspace
    ):
        connector = _create_connector(user, workspace)
        start_resp = _start_flow(auth_client, connector)
        cookie_name = oauth_browser_cookie_name()
        callback_url = f"/falcon-ai/mcp-connectors/{connector.id}/oauth/callback/"
        state = connector.oauth_state

        cb_client = APIClient()
        cb_client.cookies[cookie_name] = start_resp.cookies[cookie_name].value

        def _mark_verified(conn, code, redirect_uri):
            conn.is_verified = True
            conn.oauth_state = ""
            conn.save(update_fields=["is_verified", "oauth_state"])
            return {"access_token": "tok"}

        with (
            patch(
                "ee.falcon_ai.oauth_client.exchange_code_for_tokens",
                side_effect=_mark_verified,
            ) as mock_exchange,
            patch(
                "ee.falcon_ai.views_connectors.MCPConnectorProxy.discover_tools_sync",
                return_value={"success": True, "count": 1},
            ),
        ):
            ok_resp = cb_client.get(callback_url, {"code": "auth-code", "state": state})
            replay_resp = cb_client.get(
                callback_url, {"code": "auth-code", "state": state}
            )

        assert ok_resp.status_code == 200
        assert mock_exchange.call_count == 1
        assert replay_resp.status_code == 400
        connector.refresh_from_db()
        assert connector.is_verified is True
