"""Legacy OAuth consent is per grant, not a change to dashboard tool groups."""

from urllib.parse import parse_qs, urlsplit

import pytest
from asgiref.sync import async_to_sync
from rest_framework.test import APIClient

from accounts.authentication import decrypt_message, generate_encrypted_message
from accounts.models.user import OrgApiKey
from mcp_server.models.oauth_client import MCPOAuthClient
from mcp_server.oauth_utils import decrypt_oauth_token, hash_client_secret
from mcp_server.tests import test_streamable_transport as transport_fixtures

oauth_protocol_client = transport_fixtures.oauth_protocol_client

pytestmark = [pytest.mark.e2e, pytest.mark.django_db(transaction=True)]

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


def _approve_and_exchange(dashboard, credentials, groups):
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


def _stdio_call(client, name, session_id=None):
    response = client.post(
        "/mcp/internal/tool-call/",
        {"tool_name": name, "params": {}, "session_id": session_id},
        format="json",
    )
    assert response.status_code == 200
    assert response.data["result"]["is_error"] is False
    return response.data["session_id"]


@async_to_sync
async def _check_context_only(oauth_protocol_client, token, user):
    async with oauth_protocol_client(token=token) as client:
        names = {tool.name for tool in (await client.list_tools()).tools}
        assert "whoami" in names
        assert "list_datasets" not in names
        identity = await client.call_tool("whoami", {})
        assert not identity.isError
        assert identity.structuredContent["id"] == str(user.id)
        denied = await client.call_tool("list_datasets", {})
        assert denied.isError
        assert denied.structuredContent["error"]["code"] == "FORBIDDEN"


def test_first_grant_preserves_key_session_and_dashboard_groups(
    auth_client, api_client, client_credentials, oauth_protocol_client, user, workspace
):
    groups = ["context", "datasets"]
    configured = auth_client.put(GROUPS_URL, {"enabled_groups": groups}, format="json")
    assert configured.status_code == 200
    key = OrgApiKey.objects.create(
        user=user, organization=user.organization, workspace=workspace, type="mcp"
    )
    api_client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    session_id = _stdio_call(api_client, "list_datasets")

    first = _approve_and_exchange(auth_client, client_credentials, ["context"])
    _check_context_only(oauth_protocol_client, first["access_token"], user)

    listing = api_client.get("/mcp/internal/tools/")
    assert listing.status_code == 200
    names = {tool["name"] for tool in listing.data["result"]["tools"]}
    assert {"whoami", "list_datasets"} <= names
    for name in ("whoami", "list_datasets"):
        assert _stdio_call(api_client, name, session_id) == session_id
    settings = auth_client.get(GROUPS_URL)
    assert settings.status_code == 200
    assert settings.data["result"]["enabled_groups"] == groups

    # The internal DRF transport does not accept an MCP bearer as an API key
    # or dashboard access token, for either discovery or direct calls.
    bearer = APIClient()
    bearer.credentials(HTTP_AUTHORIZATION=f"Bearer {first['access_token']}")
    assert bearer.get("/mcp/internal/tools/").status_code == 401
    call = bearer.post(
        "/mcp/internal/tool-call/", {"tool_name": "list_datasets"}, format="json"
    )
    assert call.status_code == 401


def _refresh(credentials, token):
    return APIClient().post(
        TOKEN_URL,
        {**credentials, "grant_type": "refresh_token", "refresh_token": token},
        format="json",
    )


@pytest.mark.parametrize("groups", [["context"], []])
def test_refresh_retains_original_consent(auth_client, client_credentials, groups):
    issued = _approve_and_exchange(auth_client, client_credentials, groups)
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
    old_token = generate_encrypted_message(
        {
            "type": "mcp_refresh",
            "user_id": str(mcp_connection.user_id),
            "org_id": str(mcp_connection.organization_id),
            "client_id": client_credentials["client_id"],
            "issued_at": mcp_connection.created_at.isoformat(),
            **claims,
        }
    )
    assert decrypt_oauth_token(old_token) is None
    mcp_connection.oauth_refresh_token_encrypted = old_token
    mcp_connection.save(update_fields=["oauth_refresh_token_encrypted"])
    response = _refresh(client_credentials, old_token)
    assert response.status_code == 400
    assert response.data["error"] == "invalid_grant"
    assert "Authorize again" in response.data["error_description"]
    assert "access_token" not in response.data
