"""Legacy OAuth grant and refresh behavior at the HTTP endpoints."""

from urllib.parse import parse_qs, urlsplit

import pytest
from django.test import override_settings
from rest_framework.test import APIClient

from accounts.authentication import decrypt_message, generate_encrypted_message
from accounts.models.user import OrgApiKey
from mcp_server.models.oauth_client import MCPOAuthClient
from mcp_server.oauth_utils import decrypt_oauth_token, hash_client_secret

pytestmark = [pytest.mark.django_db(transaction=True)]

GROUPS_URL = "/mcp/config/tool-groups/"
TOKEN_URL = "/mcp/oauth/token/"
REDIRECT_URI = "https://client.example.com/callback"


@pytest.fixture
def client_credentials():
    secret = "test-client-secret"
    client = MCPOAuthClient.objects.create(
        client_id="legacy-client",
        name="Legacy client",
        client_secret_hash=hash_client_secret(secret),
        redirect_uris=[REDIRECT_URI],
    )
    return {"client_id": client.client_id, "client_secret": secret}


@pytest.fixture
def configured_key_client(auth_client, api_client, user, workspace):
    configured = auth_client.put(
        GROUPS_URL, {"enabled_groups": ["context", "datasets"]}, format="json"
    )
    assert configured.status_code == 200
    key = OrgApiKey.objects.create(
        user=user, organization=user.organization, workspace=workspace, type="mcp"
    )
    api_client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return api_client


def _approve_and_exchange(dashboard, credentials, groups):
    # ``dashboard`` carries the user's own sign-in: consent needs it.
    consent = dashboard.post(
        "/mcp/oauth/consent/",
        {
            "client_id": credentials["client_id"],
            "redirect_uri": REDIRECT_URI,
            "approved": True,
            "selected_groups": groups,
        },
        format="json",
    )
    assert consent.status_code == 200
    redirect = urlsplit(consent.data["result"]["redirect_url"])
    [code] = parse_qs(redirect.query)["code"]
    response = APIClient().post(
        TOKEN_URL,
        {
            **credentials,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
        },
        format="json",
    )
    assert response.status_code == 200
    return response.data


def _assert_key_and_dashboard_groups(dashboard, key_client):
    settings = dashboard.get(GROUPS_URL)
    assert settings.status_code == 200
    assert settings.data["result"]["enabled_groups"] == ["context", "datasets"]
    listing = key_client.get("/mcp/internal/tools/")
    assert listing.status_code == 200
    names = {tool["name"] for tool in listing.data["result"]["tools"]}
    assert {"whoami", "list_datasets"} <= names


def _refresh(credentials, token):
    return APIClient().post(
        TOKEN_URL,
        {**credentials, "grant_type": "refresh_token", "refresh_token": token},
        format="json",
    )


def _retired_refresh_token(connection, credentials, **claims):
    return generate_encrypted_message(
        {
            "type": "mcp_refresh",
            "user_id": str(connection.user_id),
            "org_id": str(connection.organization_id),
            "client_id": credentials["client_id"],
            "issued_at": connection.created_at.isoformat(),
            **claims,
        }
    )


def test_first_grant_preserves_key_listing_and_dashboard_groups(
    auth_client, signed_in_client, configured_key_client, client_credentials
):
    issued = _approve_and_exchange(signed_in_client, client_credentials, ["context"])
    assert issued["scope"] == "context"
    _assert_key_and_dashboard_groups(auth_client, configured_key_client)


@pytest.mark.parametrize("groups", [["context"], []])
def test_refresh_retains_original_consent(signed_in_client, client_credentials, groups):
    issued = _approve_and_exchange(signed_in_client, client_credentials, groups)
    # Check the wire payload against the previous decoder's exact allowlist,
    # independently of the new decoder. An old worker must reject this token.
    wire_type = decrypt_message(issued["refresh_token"])["type"]
    assert wire_type not in ("mcp_oauth", "mcp_refresh")
    refreshed = _refresh(client_credentials, issued["refresh_token"])
    assert refreshed.status_code == 200
    assert refreshed.data["scope"] == ",".join(groups)
    assert decrypt_oauth_token(refreshed.data["access_token"])["scope"] == groups


@pytest.mark.parametrize(
    "claims", [{}, {"scope": ["context"]}], ids=["unscoped", "scoped"]
)
def test_old_refresh_type_requires_reauthorization(
    client_credentials, mcp_connection, claims
):
    # The old type is not accepted, even if the token carries a scope.
    old_token = _retired_refresh_token(mcp_connection, client_credentials, **claims)
    assert decrypt_oauth_token(old_token) is None
    mcp_connection.oauth_refresh_token_encrypted = old_token
    mcp_connection.save(update_fields=["oauth_refresh_token_encrypted"])
    response = _refresh(client_credentials, old_token)
    assert response.status_code == 400
    assert response.data["error"] == "invalid_grant"
    assert response.data["error_description"] == "Authorize again to renew this grant"
    assert "access_token" not in response.data


@override_settings(
    MCP_OAUTH_TOKEN_INVALID_ATTEMPT_LIMIT=5,
    MCP_OAUTH_TOKEN_IP_THROTTLE_RATE="100/min",
    MCP_OAUTH_TOKEN_CLIENT_THROTTLE_RATE="100/min",
)
def test_retired_refresh_retries_do_not_lock_out_scoped_refresh(
    signed_in_client, client_credentials, mcp_connection
):
    old_token = _retired_refresh_token(mcp_connection, client_credentials)
    issued = _approve_and_exchange(signed_in_client, client_credentials, ["context"])
    for _ in range(6):
        response = _refresh(client_credentials, old_token)
        assert response.status_code == 400
        assert response.data["error"] == "invalid_grant"
    refreshed = _refresh(client_credentials, issued["refresh_token"])
    assert refreshed.status_code == 200
    assert refreshed.data["scope"] == "context"
