"""Legacy OAuth refresh-token rotation at POST /mcp/oauth/token/."""

import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from django.core.cache import cache
from django.db import connection as db_connection
from django.test import override_settings
from rest_framework.test import APIClient

from accounts.authentication import decrypt_message
from mcp_server.mcp_app import _authenticate_via_oauth
from mcp_server.models.connection import MCPConnection
from mcp_server.models.oauth_client import MCPOAuthClient
from mcp_server.oauth_utils import (
    SCOPED_REFRESH_TOKEN_TYPE,
    decrypt_oauth_token,
    generate_refresh_token,
    hash_client_secret,
)
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = [pytest.mark.django_db(transaction=True)]

CONSENT_URL = "/mcp/oauth/consent/"
TOKEN_URL = "/mcp/oauth/token/"
REDIRECT_URI = "https://client.example.com/callback"


@pytest.fixture
def client_credentials():
    secret = "legacy-rotation-secret"
    client = MCPOAuthClient.objects.create(
        client_id="legacy-rotation-client",
        name="Legacy rotation client",
        client_secret_hash=hash_client_secret(secret),
        redirect_uris=[REDIRECT_URI],
    )
    return {"client_id": client.client_id, "client_secret": secret}


def _approve_and_exchange(dashboard, credentials, groups):
    consent = dashboard.post(
        CONSENT_URL,
        {
            "client_id": credentials["client_id"],
            "redirect_uri": REDIRECT_URI,
            "approved": True,
            "selected_groups": groups,
        },
        format="json",
    )
    assert consent.status_code == 200, consent.data
    redirect = urlsplit(consent.data["result"]["redirect_url"])
    [code] = parse_qs(redirect.query)["code"]
    exchange = APIClient().post(
        TOKEN_URL,
        {
            **credentials,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
        },
        format="json",
    )
    assert exchange.status_code == 200, exchange.data
    return exchange.data


def _post_refresh(credentials, token, *, remote_addr="198.51.100.11"):
    return APIClient().post(
        TOKEN_URL,
        {
            **credentials,
            "grant_type": "refresh_token",
            "refresh_token": token,
        },
        format="json",
        REMOTE_ADDR=remote_addr,
    )


def _authenticated_context(access_token):
    try:
        return _authenticate_via_oauth(access_token)
    finally:
        clear_workspace_context()


def test_refresh_rotates_token_persists_successor_and_rejects_replay(
    signed_in_client, client_credentials, user, workspace
):
    issued = _approve_and_exchange(signed_in_client, client_credentials, ["context"])
    first_refresh = issued["refresh_token"]

    refreshed = _post_refresh(client_credentials, first_refresh)

    assert refreshed.status_code == 200, refreshed.data
    second_refresh = refreshed.data["refresh_token"]
    assert second_refresh
    assert second_refresh != first_refresh
    assert refreshed.data["token_type"] == "Bearer"
    assert refreshed.data["expires_in"] == 3600
    assert refreshed.data["scope"] == "context"

    second_payload = decrypt_message(second_refresh)
    assert second_payload["type"] == SCOPED_REFRESH_TOKEN_TYPE
    assert second_payload["scope"] == ["context"]
    assert second_payload["client_id"] == client_credentials["client_id"]

    conn = MCPConnection.no_workspace_objects.get(
        user=user, workspace=workspace, deleted=False
    )
    assert conn.oauth_refresh_token_encrypted == second_refresh
    assert conn.oauth_token_encrypted == refreshed.data["access_token"]
    assert _authenticated_context(refreshed.data["access_token"]) is not None

    replay = _post_refresh(client_credentials, first_refresh)
    assert replay.status_code == 400, replay.data
    assert replay.data["error"] == "invalid_grant"
    assert "access_token" not in replay.data
    assert "refresh_token" not in replay.data

    conn.refresh_from_db()
    assert conn.oauth_refresh_token_encrypted == second_refresh
    assert conn.oauth_token_encrypted == refreshed.data["access_token"]

    chained = _post_refresh(client_credentials, second_refresh)
    assert chained.status_code == 200, chained.data
    third_refresh = chained.data["refresh_token"]
    assert third_refresh not in (first_refresh, second_refresh)
    assert chained.data["scope"] == "context"
    assert _authenticated_context(chained.data["access_token"]) is not None

    conn.refresh_from_db()
    assert conn.oauth_refresh_token_encrypted == third_refresh

    second_replay = _post_refresh(client_credentials, second_refresh)
    assert second_replay.status_code == 400, second_replay.data
    assert second_replay.data["error"] == "invalid_grant"


def test_refresh_rotation_preserves_empty_scope_and_workspace_binding(
    signed_in_client, client_credentials, workspace
):
    issued = _approve_and_exchange(signed_in_client, client_credentials, [])
    first_refresh = issued["refresh_token"]

    first_rotation = _post_refresh(client_credentials, first_refresh)
    assert first_rotation.status_code == 200, first_rotation.data
    second_refresh = first_rotation.data["refresh_token"]
    assert second_refresh != first_refresh
    assert first_rotation.data["scope"] == ""

    access_claims = decrypt_oauth_token(first_rotation.data["access_token"])
    assert access_claims is not None
    assert access_claims["scope"] == []
    assert access_claims["workspace_id"] == str(workspace.id)

    second_rotation = _post_refresh(client_credentials, second_refresh)
    assert second_rotation.status_code == 200, second_rotation.data
    assert second_rotation.data["refresh_token"] not in (first_refresh, second_refresh)
    assert second_rotation.data["scope"] == ""

    replay = _post_refresh(client_credentials, first_refresh)
    assert replay.status_code == 400, replay.data
    assert replay.data["error"] == "invalid_grant"


def test_wrong_client_refresh_is_rejected_without_rotating_stored_token(
    signed_in_client, client_credentials, user, workspace
):
    other_secret = "other-client-secret"
    other_client = MCPOAuthClient.objects.create(
        client_id="other-legacy-client",
        name="Other legacy client",
        client_secret_hash=hash_client_secret(other_secret),
        redirect_uris=[REDIRECT_URI],
    )
    other_credentials = {
        "client_id": other_client.client_id,
        "client_secret": other_secret,
    }

    issued = _approve_and_exchange(signed_in_client, client_credentials, ["context"])
    original_refresh = issued["refresh_token"]

    foreign = _post_refresh(
        other_credentials, original_refresh, remote_addr="198.51.100.12"
    )
    assert foreign.status_code == 400, foreign.data
    assert foreign.data["error"] == "invalid_grant"
    assert "access_token" not in foreign.data
    assert "refresh_token" not in foreign.data

    conn = MCPConnection.no_workspace_objects.get(
        user=user, workspace=workspace, deleted=False
    )
    assert conn.oauth_refresh_token_encrypted == original_refresh

    legitimate = _post_refresh(client_credentials, original_refresh)
    assert legitimate.status_code == 200, legitimate.data
    assert legitimate.data["refresh_token"] != original_refresh


@override_settings(
    MCP_OAUTH_TOKEN_INVALID_ATTEMPT_LIMIT=2,
    MCP_OAUTH_TOKEN_IP_THROTTLE_RATE="100/min",
    MCP_OAUTH_TOKEN_CLIENT_THROTTLE_RATE="100/min",
)
def test_replayed_refresh_counts_toward_invalid_attempt_lockout(
    signed_in_client, client_credentials
):
    issued = _approve_and_exchange(signed_in_client, client_credentials, ["context"])
    consumed_refresh = issued["refresh_token"]

    rotated = _post_refresh(
        client_credentials, consumed_refresh, remote_addr="198.51.100.15"
    )
    assert rotated.status_code == 200, rotated.data

    for _ in range(2):
        replay = _post_refresh(
            client_credentials, consumed_refresh, remote_addr="198.51.100.15"
        )
        assert replay.status_code == 400, replay.data
        assert replay.data["error"] == "invalid_grant"

    locked = _post_refresh(
        client_credentials, consumed_refresh, remote_addr="198.51.100.15"
    )
    assert locked.status_code == 429, locked.data
    assert "Retry-After" in locked


@override_settings(
    MCP_OAUTH_TOKEN_IP_THROTTLE_RATE="100/min",
    MCP_OAUTH_TOKEN_CLIENT_THROTTLE_RATE="100/min",
)
def test_concurrent_refresh_requests_on_postgres_rotate_once(
    signed_in_client, client_credentials, user, workspace
):
    """Two threads both read the current refresh token before either updates
    the connection row. Exactly one may succeed and persist its successor."""
    issued = _approve_and_exchange(signed_in_client, client_credentials, ["context"])
    initial_refresh = issued["refresh_token"]
    both_read = threading.Barrier(2)

    def synchronized_generate(*args, **kwargs):
        both_read.wait(timeout=10)
        return generate_refresh_token(*args, **kwargs)

    def run_refresh(index):
        try:
            return _post_refresh(
                client_credentials,
                initial_refresh,
                remote_addr=f"198.51.100.{30 + index}",
            )
        finally:
            db_connection.close()

    try:
        with patch(
            "mcp_server.views.oauth.generate_refresh_token",
            side_effect=synchronized_generate,
        ):
            with ThreadPoolExecutor(max_workers=2) as pool:
                responses = list(pool.map(run_refresh, range(2)))
    finally:
        cache.clear()

    statuses = sorted(response.status_code for response in responses)
    assert statuses == [200, 400], [response.data for response in responses]

    winner = next(response for response in responses if response.status_code == 200)
    loser = next(response for response in responses if response.status_code == 400)

    assert loser.data["error"] == "invalid_grant"
    assert "access_token" not in loser.data
    assert "refresh_token" not in loser.data

    rotated_refresh = winner.data["refresh_token"]
    assert rotated_refresh
    assert rotated_refresh != initial_refresh

    conn = MCPConnection.no_workspace_objects.get(
        user=user, workspace=workspace, deleted=False
    )
    assert conn.oauth_refresh_token_encrypted == rotated_refresh
    assert conn.oauth_token_encrypted == winner.data["access_token"]

    followup = _post_refresh(
        client_credentials, rotated_refresh, remote_addr="198.51.100.32"
    )
    assert followup.status_code == 200, followup.data
    assert followup.data["refresh_token"] not in (initial_refresh, rotated_refresh)
