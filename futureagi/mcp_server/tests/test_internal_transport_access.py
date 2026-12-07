"""The internal tool routes (/mcp/internal/, used by the stdio proxy) follow the
user's MCP setting for the workspace, as /mcp does. Every caller is refused
once the user turns MCP off: an organization API key and a signed-in session
alike. All users, workspaces and keys are synthetic.
"""

from uuid import uuid4

import pytest
from rest_framework.test import APIClient

from accounts.models.user import OrgApiKey
from mcp_server.models.connection import MCPConnection
from mcp_server.models.session import MCPSession
from mcp_server.models.usage import MCPUsageRecord

pytestmark = pytest.mark.django_db

TOOL_CALL_URL = "/mcp/internal/tool-call/"
TOOL_LIST_URL = "/mcp/internal/tools/"


def _key_client(user, workspace):
    """A client that authenticates with a real organization API key pair."""
    key = OrgApiKey.objects.create(
        name="Internal transport key",
        api_key=f"internal-{uuid4().hex}",
        secret_key=uuid4().hex,
        organization=user.organization,
        workspace=workspace,
        user=user,
        type="mcp",
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


@pytest.fixture(params=["api-key", "session"])
def caller(request, user, workspace):
    if request.param == "api-key":
        return _key_client(user, workspace)
    return request.getfixturevalue("auth_client")


def _set_mcp_access(user, workspace, active):
    # As the settings toggle does: the user's connection to the workspace.
    return MCPConnection.no_workspace_objects.update_or_create(
        user=user,
        workspace=workspace,
        deleted=False,
        defaults={"organization": user.organization, "is_active": active},
    )[0]


def test_turned_off_connection_refuses_a_tool_call(caller, user, workspace):
    connection = _set_mcp_access(user, workspace, active=False)

    response = caller.post(
        TOOL_CALL_URL, {"tool_name": "whoami", "params": {}}, format="json"
    )

    assert response.status_code == 403, response.content
    # Refused before any session or usage row is written, and the setting
    # stays off.
    assert not MCPSession.objects.filter(user=user).exists()
    assert not MCPUsageRecord.objects.filter(user=user).exists()
    connection.refresh_from_db()
    assert connection.is_active is False


def test_turned_off_connection_refuses_the_tool_list(caller, user, workspace):
    _set_mcp_access(user, workspace, active=False)

    response = caller.get(TOOL_LIST_URL)

    assert response.status_code == 403, response.content


@pytest.mark.parametrize("state", ["on", "none-yet"])
def test_connection_on_or_not_made_yet_lists_tools(caller, user, workspace, state):
    if state == "on":
        _set_mcp_access(user, workspace, active=True)

    response = caller.get(TOOL_LIST_URL)

    assert response.status_code == 200, response.content
    assert response.data["status"] is True
