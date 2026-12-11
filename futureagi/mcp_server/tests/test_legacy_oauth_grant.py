"""Legacy OAuth consent is per grant, not a change to dashboard tool groups."""

import pytest
from asgiref.sync import async_to_sync
from rest_framework.test import APIClient

from mcp_server.tests import test_legacy_oauth_refresh as refresh_helpers
from mcp_server.tests import test_streamable_transport as transport_fixtures

client_credentials = refresh_helpers.client_credentials
configured_key_client = refresh_helpers.configured_key_client
oauth_protocol_client = transport_fixtures.oauth_protocol_client

pytestmark = [pytest.mark.e2e, pytest.mark.django_db(transaction=True)]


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
    auth_client,
    signed_in_client,
    configured_key_client,
    client_credentials,
    oauth_protocol_client,
    user,
):
    session_id = _stdio_call(configured_key_client, "list_datasets")

    first = refresh_helpers._approve_and_exchange(
        signed_in_client, client_credentials, ["context"]
    )
    _check_context_only(oauth_protocol_client, first["access_token"], user)

    refresh_helpers._assert_key_and_dashboard_groups(auth_client, configured_key_client)
    for name in ("whoami", "list_datasets"):
        assert _stdio_call(configured_key_client, name, session_id) == session_id

    # The internal DRF transport does not accept an MCP bearer as an API key
    # or dashboard access token, for either discovery or direct calls.
    bearer = APIClient()
    bearer.credentials(HTTP_AUTHORIZATION=f"Bearer {first['access_token']}")
    assert bearer.get("/mcp/internal/tools/").status_code == 401
    call = bearer.post(
        "/mcp/internal/tool-call/", {"tool_name": "list_datasets"}, format="json"
    )
    assert call.status_code == 401
