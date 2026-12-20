"""GET /agentcc/gateways/{id}/mcp-served-tools/: the tools the gateway's MCP
runtime serves the caller's organization.

The gateway is stubbed at ``GatewayClient._request``, so each reply also goes
through the typed contract check in ``gateway_admin.mcp.list_served_tools``.
"""

import uuid
from unittest.mock import patch

import pytest
from django.test import override_settings
from django.urls import reverse

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from agentcc import mcp_features as features
from agentcc.services.gateway_client import GatewayClient, GatewayClientError
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = [pytest.mark.integration, pytest.mark.api, pytest.mark.django_db]

SERVED_TOOLS = "/agentcc/gateways/default/mcp-served-tools/"

IDENTITY = {
    "platform": "composio",
    "toolkit_slug": "github",
    "toolkit_name": "GitHub",
    "source": "from server configuration",
}
# As the gateway sends it; the console keeps the identity fields only.
GATEWAY_TOOL = {
    "name": "github_create_issue",
    "server_id": "github",
    "upstream_name": "create_issue",
    "revision": "rev-1",
    "quarantined": False,
    "identity": IDENTITY,
    "description": "Create an issue",
    "input_schema": {"type": "object"},
}
SERVED_TOOL = {
    "name": "github_create_issue",
    "server_id": "github",
    "upstream_name": "create_issue",
    "revision": "rev-1",
    "quarantined": False,
    "identity": IDENTITY,
}


def _gateway(*, returns=None, raises=None):
    """Stub the admin HTTP call; the recorded call includes ``self``."""
    kwargs = {"side_effect": raises} if raises is not None else {}
    if raises is None:
        kwargs["return_value"] = returns
    return patch.object(GatewayClient, "_request", autospec=True, **kwargs)


def _body(response, status):
    assert response.status_code == status, response.content[:500]
    return response.json()


def _member_client(organization, workspace, role, level, *, active=True):
    actor = User.objects.create_user(
        email=f"mcp-member-{uuid.uuid4().hex}@futureagi.com",
        name="MCP Member",
        organization=organization,
        organization_role=role,
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=actor,
        organization=organization,
        role=role,
        level=level,
        is_active=active,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=actor,
        workspace=workspace,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        organization_membership=membership,
        is_active=True,
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=actor)
    client.set_workspace(workspace)
    return client


@pytest.fixture
def viewer_client(organization, workspace):
    return _member_client(
        organization, workspace, OrganizationRoles.MEMBER_VIEW_ONLY, Level.VIEWER
    )


def test_route_name():
    assert (
        reverse("agentcc-gateway-mcp-served-tools", kwargs={"pk": "default"})
        == SERVED_TOOLS
    )


def test_lists_the_served_tools_of_the_callers_organization(
    auth_client, organization
):
    Organization.objects.create(name="Other MCP Org")
    with _gateway(returns={"tools": [GATEWAY_TOOL]}) as served:
        response = auth_client.get(
            SERVED_TOOLS, {"vs": "", "key_id": "key-1", "server_id": "github"}
        )
    assert _body(response, 200) == {"status": True, "result": [SERVED_TOOL]}
    _, method, path = served.call_args.args
    assert (method, path) == ("GET", "/-/mcp/served-tools")
    assert served.call_args.kwargs["params"] == {
        "org_id": str(organization.id),
        "vs": "",
        "key_id": "key-1",
        "server_id": "github",
    }


def test_no_served_tools_is_an_empty_list(auth_client):
    with _gateway(returns={"tools": []}):
        response = auth_client.get(SERVED_TOOLS)
    assert _body(response, 200) == {"status": True, "result": []}


def test_a_viewer_may_read_the_served_tools(viewer_client, organization):
    with _gateway(returns={"tools": [GATEWAY_TOOL]}) as served:
        response = viewer_client.get(SERVED_TOOLS)
    assert _body(response, 200) == {"status": True, "result": [SERVED_TOOL]}
    assert served.call_args.kwargs["params"]["org_id"] == str(organization.id)


def test_a_former_member_is_refused(organization, workspace):
    client = _member_client(
        organization, workspace, OrganizationRoles.ADMIN, Level.ADMIN, active=False
    )
    with _gateway(returns={"tools": [GATEWAY_TOOL]}) as served:
        response = client.get(SERVED_TOOLS)
    assert response.status_code == 403, response.content[:500]
    served.assert_not_called()


def test_signed_out_is_refused(organization):
    with _gateway(returns={"tools": []}) as served:
        response = WorkspaceAwareAPIClient().get(SERVED_TOOLS)
    assert response.status_code in (401, 403)
    served.assert_not_called()


@pytest.mark.parametrize("field", ["org_id", "page"])
def test_unknown_query_fields_are_refused(field, auth_client):
    other = Organization.objects.create(name="Other MCP Org")
    with _gateway(returns={"tools": []}) as served:
        response = auth_client.get(SERVED_TOOLS, {field: str(other.id)})
    assert response.status_code == 400, response.content[:500]
    served.assert_not_called()


def test_an_organization_unknown_to_the_runtime_serves_no_tools(auth_client):
    error = GatewayClientError("x", status_code=404, error_code="org_not_found")
    with _gateway(raises=error):
        response = auth_client.get(SERVED_TOOLS)
    assert _body(response, 200) == {"status": True, "result": []}


@pytest.mark.parametrize(
    "code", ["virtual_server_not_found", "key_not_found", "server_not_found"]
)
def test_an_unknown_filter_value_is_a_400_with_the_gateway_code(code, auth_client):
    error = GatewayClientError("x", status_code=404, error_code=code)
    with _gateway(raises=error):
        response = auth_client.get(SERVED_TOOLS, {"server_id": "missing"})
    assert _body(response, 400)["code"] == code


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (
            GatewayClientError(
                "x", status_code=503, error_code="mcp_tenancy_unavailable"
            ),
            503,
        ),
        (GatewayClientError("x", status_code=401, plain_error_code="auth"), 502),
        (GatewayClientError("Cannot connect to gateway"), 502),
    ],
)
def test_a_runtime_that_cannot_answer_is_reported_as_unavailable(
    error, status, auth_client
):
    with _gateway(raises=error):
        response = auth_client.get(SERVED_TOOLS)
    assert _body(response, status)["code"] == "gateway_unavailable"


@pytest.mark.parametrize(
    "tool",
    [
        {**GATEWAY_TOOL, "quarantined": True},
        {key: value for key, value in GATEWAY_TOOL.items() if key != "identity"},
        {**GATEWAY_TOOL, "unexpected": "field"},
    ],
)
def test_a_reply_outside_the_contract_is_not_served(tool, auth_client):
    with _gateway(returns={"tools": [tool]}):
        response = auth_client.get(SERVED_TOOLS)
    assert _body(response, 502)["code"] == "gateway_unavailable"


@override_settings(**{features.VIRTUAL_SERVERS: False})
def test_a_named_virtual_server_needs_the_virtual_servers_switch(auth_client):
    with _gateway(returns={"tools": [GATEWAY_TOOL]}) as served:
        refused = auth_client.get(SERVED_TOOLS, {"vs": "vs-1"})
        default_view = auth_client.get(SERVED_TOOLS)
    assert refused.status_code == 404
    assert refused.json()["code"] == "mcp_virtual_servers_disabled"
    assert _body(default_view, 200)["result"] == [SERVED_TOOL]
    served.assert_called_once()
