"""The console routes over the gateway's MCP admin API: served tools,
approvals and the connection probe.

The gateway is stubbed at the GatewayClient method each route calls, with
replies shaped as the gateway's admin handlers write them.
"""

import socket
import uuid
from unittest.mock import patch

import httpx
import pytest
from django.urls import reverse
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from agentcc.models.api_key import AgentccAPIKey
from agentcc.permissions import GATEWAY_ADMIN_MESSAGE, MEMBERSHIP_REQUIRED
from agentcc.services.gateway_client import (
    MCP_PROBE_TIMEOUT,
    GatewayClient,
    GatewayClientError,
    gateway_error_code,
)
from agentcc.services.mcp_safe_fetch import PRIVATE_ALLOW_ENV
from agentcc.views.mcp_approvals import (
    APPROVAL_NOT_FOUND,
    DECISION_NEEDS_SIGN_IN,
    MCPApprovalDecisionView,
)
from agentcc.views.mcp_probe import (
    CREDENTIAL_ID_REFUSED,
    PROBE_RATE,
    PROBE_REFUSED,
    PROBE_URL_REFUSED,
)
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = [pytest.mark.integration, pytest.mark.api, pytest.mark.django_db]

SERVED_TOOLS = "/agentcc/gateways/default/mcp-served-tools/"
APPROVALS = "/agentcc/mcp/approvals/"
APPROVAL_ID = "c2VhbGVkLWFwcHJvdmFsLWlk"
DECISION = f"{APPROVALS}{APPROVAL_ID}/decision/"
PROBE = "/agentcc/mcp/probe/"
ARGS_HASH = "ab" * 32
PUBLIC_HOST = "mcp.example.test"
# A host name an operator can list; it resolves to a private address.
PRIVATE_HOST = "mcp.internal.test"
PRIVATE_HOST_ADDRESS = "10.0.0.7"
UNRESOLVED_HOST = "nowhere.example.test"
TEST_HOSTS = {PUBLIC_HOST: "93.184.216.34", PRIVATE_HOST: PRIVATE_HOST_ADDRESS}

TOOL = {
    "name": "github_create_issue",
    "server_id": "github",
    "upstream_name": "create_issue",
    "revision": "rev-1",
    "quarantined": False,
    "identity": {
        "platform": "composio",
        "toolkit_slug": "github",
        "toolkit_name": "GitHub",
    },
    "description": "Create an issue",
    "input_schema": {"type": "object"},
}

PROBE_RESULT = {
    "ok": True,
    "era": "2025-06-18",
    "server_info": {"name": "docs", "version": "1.0.0"},
    "tool_count": 1,
    "tools_hash": "tools-hash",
    "tools": [{"name": "search", "read_only_hint": True}],
    "latency_ms": 42,
    "error": None,
}


def _approval(organization, **fields):
    return {
        "approval_id": APPROVAL_ID,
        "org_id": str(organization.id),
        "virtual_server_id": "vs-1",
        "tool": "github_create_issue",
        "args_hash": ARGS_HASH,
        "principal": {"kind": "key", "key_id": "key-1"},
        "status": "pending",
        "requested_at": "2026-12-12T10:00:00.123456789Z",
        "expires_at": "2026-12-12T10:15:00Z",
        **fields,
    }


def _gateway(method, *, returns=None, raises=None):
    """Stub one GatewayClient method; the recorded call includes ``self``."""
    if raises is not None:
        return patch.object(GatewayClient, method, autospec=True, side_effect=raises)
    return patch.object(GatewayClient, method, autospec=True, return_value=returns)


def _body(response, status):
    assert response.status_code == status, response.content[:500]
    return response.json()


@pytest.fixture
def role_client(organization, workspace):
    def make(role, level, *, active=True):
        actor = User.objects.create_user(
            email=f"mcp-admin-{uuid.uuid4().hex}@futureagi.com",
            name="MCP User",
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
        return client, actor

    return make


@pytest.fixture
def public_dns():
    """Resolve the test MCP hosts to their addresses in ``TEST_HOSTS`` and
    fail ``UNRESOLVED_HOST``; leave every other lookup to the system
    resolver."""
    resolve = socket.getaddrinfo

    def lookup(host, *args, **kwargs):
        if host in TEST_HOSTS:
            sockaddr = (TEST_HOSTS[host], 0)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", sockaddr)]
        if host == UNRESOLVED_HOST:
            raise socket.gaierror(socket.EAI_NONAME, "not found")
        return resolve(host, *args, **kwargs)

    with patch(
        "agentcc.services.mcp_safe_fetch.socket.getaddrinfo", side_effect=lookup
    ):
        yield


def _named(row, *, requested_by=None, decided_by_name=None):
    """``row`` as the console returns it, with the names it adds."""
    return {
        **row,
        "requested_by": requested_by or {},
        "decided_by_name": decided_by_name,
    }


def test_routes():
    assert (
        reverse("agentcc-gateway-mcp-served-tools", kwargs={"pk": "default"})
        == SERVED_TOOLS
    )
    assert reverse("agentcc-mcp-approvals") == APPROVALS
    assert (
        reverse("agentcc-mcp-approval-decision", kwargs={"approval_id": APPROVAL_ID})
        == DECISION
    )
    assert reverse("agentcc-mcp-probe") == PROBE


# --- Served tools ----------------------------------------------------------


@pytest.mark.parametrize("role", ["owner", "admin"])
def test_served_tools_lists_the_gateway_rows(
    role, auth_client, organization, role_client
):
    client = (
        auth_client
        if role == "owner"
        else role_client(OrganizationRoles.ADMIN, Level.ADMIN)[0]
    )
    with _gateway("mcp_served_tools", returns=(200, {"tools": [TOOL]})) as served:
        response = client.get(
            SERVED_TOOLS, {"vs": "vs-1", "key_id": "", "server_id": ""}
        )
    assert _body(response, 200) == {"status": True, "result": [TOOL]}
    _, org_id = served.call_args.args
    assert org_id == str(organization.id)
    assert served.call_args.kwargs == {"vs": "vs-1", "key_id": "", "server_id": ""}


def test_served_tools_with_no_tools_is_an_empty_list(auth_client):
    with _gateway("mcp_served_tools", returns=(200, {"tools": None})):
        response = auth_client.get(SERVED_TOOLS)
    assert _body(response, 200) == {"status": True, "result": []}


@pytest.mark.parametrize(
    ("role", "level"),
    [
        (OrganizationRoles.MEMBER, Level.MEMBER),
        (OrganizationRoles.MEMBER_VIEW_ONLY, Level.VIEWER),
    ],
)
def test_served_tools_lists_the_rows_for_members_and_viewers(
    role, level, organization, role_client
):
    client, _ = role_client(role, level)
    with _gateway("mcp_served_tools", returns=(200, {"tools": [TOOL]})) as served:
        response = client.get(SERVED_TOOLS)
    assert _body(response, 200) == {"status": True, "result": [TOOL]}
    assert served.call_args.args[1] == str(organization.id)


def test_served_tools_refuses_a_former_member(role_client):
    client, _ = role_client(OrganizationRoles.ADMIN, Level.ADMIN, active=False)
    with _gateway("mcp_served_tools", returns=(200, {"tools": [TOOL]})) as served:
        response = client.get(SERVED_TOOLS)
    assert _body(response, 403)["detail"] == MEMBERSHIP_REQUIRED
    served.assert_not_called()


@pytest.mark.parametrize("field", ["org_id", "page"])
def test_served_tools_refuses_unknown_query_fields(field, auth_client):
    other = Organization.objects.create(name="Other MCP Org")
    with _gateway("mcp_served_tools", returns=(200, {"tools": []})) as served:
        response = auth_client.get(SERVED_TOOLS, {field: str(other.id)})
    assert _body(response, 400)["details"] == {field: ["Unknown field."]}
    served.assert_not_called()


def test_served_tools_reads_only_the_callers_organization(auth_client, organization):
    Organization.objects.create(name="Other MCP Org")
    with _gateway("mcp_served_tools", returns=(200, {"tools": []})) as served:
        _body(auth_client.get(SERVED_TOOLS), 200)
    assert served.call_args.args[1] == str(organization.id)


@pytest.mark.parametrize(
    ("reply", "status", "code"),
    [
        (
            (404, {"error": {"code": "server_not_found", "message": "x"}}),
            404,
            "server_not_found",
        ),
        (
            (404, {"error": {"code": "org_not_found", "message": "x"}}),
            404,
            "org_not_found",
        ),
        ((404, None), 502, "gateway_unavailable"),
        (
            (503, {"error": {"code": "mcp_tenancy_unavailable", "message": "x"}}),
            502,
            "gateway_unavailable",
        ),
        ((401, {"error": "unauthorized"}), 502, "gateway_unavailable"),
    ],
)
def test_served_tools_maps_gateway_errors(reply, status, code, auth_client):
    with _gateway("mcp_served_tools", returns=reply) as served:
        response = auth_client.get(SERVED_TOOLS, {"server_id": "github"})
    assert _body(response, status)["code"] == code
    served.assert_called_once()


def test_served_tools_without_a_gateway_reply_is_502(auth_client):
    error = GatewayClientError("failed", status_code=502)
    with _gateway("mcp_served_tools", raises=error) as served:
        response = auth_client.get(SERVED_TOOLS)
    assert _body(response, 502)["code"] == "gateway_unavailable"
    served.assert_called_once()


# --- Approvals list --------------------------------------------------------


@pytest.mark.parametrize(
    ("role", "level"),
    [
        (OrganizationRoles.ADMIN, Level.ADMIN),
        (OrganizationRoles.MEMBER, Level.MEMBER),
        (OrganizationRoles.MEMBER_VIEW_ONLY, Level.VIEWER),
    ],
)
def test_approvals_list_pages_the_gateway_rows(role, level, organization, role_client):
    client, _ = role_client(role, level)
    row = _approval(organization)
    reply = (200, {"approvals": [row], "next_cursor": "cursor-2"})
    with _gateway("mcp_approvals", returns=reply) as approvals:
        response = client.get(
            APPROVALS, {"status": "pending", "cursor": "cursor-1", "limit": "50"}
        )
    assert _body(response, 200) == {
        "status": True,
        "result": [_named(row)],
        "next_cursor": "cursor-2",
    }
    assert response["Cache-Control"] == "no-store"
    assert approvals.call_args.args[1] == str(organization.id)
    assert approvals.call_args.kwargs == {
        "status": "pending",
        "cursor": "cursor-1",
        "limit": 50,
    }


def test_approvals_list_with_no_rows_is_an_empty_list(auth_client, organization):
    with _gateway("mcp_approvals", returns=(200, {"approvals": None})) as approvals:
        response = auth_client.get(APPROVALS)
    assert _body(response, 200) == {
        "status": True,
        "result": [],
        "next_cursor": None,
    }
    assert approvals.call_args.args[1] == str(organization.id)
    assert approvals.call_args.kwargs == {"status": "", "cursor": "", "limit": None}


def test_approvals_list_names_requesters_and_deciders_of_the_organization(
    auth_client, user, organization, role_client
):
    _, admin = role_client(OrganizationRoles.ADMIN, Level.ADMIN)
    admin.name = "Grace Hopper"
    admin.save(update_fields=["name"])
    _, former = role_client(OrganizationRoles.ADMIN, Level.ADMIN, active=False)
    # An account of the organization from before memberships: no row.
    legacy = User.objects.create_user(
        email=f"mcp-legacy-{uuid.uuid4().hex}@futureagi.com",
        name="Lin Legacy",
        organization=organization,
        organization_role=OrganizationRoles.ADMIN,
    )
    other_org = Organization.objects.create(name="Other MCP Org")
    outsider = User.objects.create_user(
        email=f"mcp-outsider-{uuid.uuid4().hex}@futureagi.com",
        name="Outside Person",
        organization=other_org,
        organization_role=OrganizationRoles.OWNER,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=outsider,
        organization=other_org,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    AgentccAPIKey.no_workspace_objects.create(
        organization=organization,
        gateway_key_id="key-1",
        name="Shop agent key",
        owner="Ada Lovelace",
    )
    AgentccAPIKey.no_workspace_objects.create(
        organization=other_org, gateway_key_id="key-other", name="Their key"
    )
    rows = [
        # A key's call, decided by a current Admin.
        _approval(
            organization,
            status="approved",
            decided_by=str(admin.pk),
            decided_at="2026-12-12T10:01:00Z",
        ),
        # A call made for a current member, decided by the Owner.
        _approval(
            organization,
            principal={"kind": "admin", "user_id": str(admin.pk)},
            status="denied",
            decided_by=str(user.pk),
            decided_at="2026-12-12T10:01:00Z",
        ),
        # Another organization's key and person, and a former member.
        _approval(
            organization,
            principal={"kind": "admin", "key_id": "key-other"},
            status="denied",
            decided_by=str(outsider.pk),
            decided_at="2026-12-12T10:01:00Z",
        ),
        _approval(
            organization,
            principal={"kind": "oauth", "user_id": str(former.pk), "client_id": "c"},
            status="denied",
            decided_by=str(former.pk),
            decided_at="2026-12-12T10:01:00Z",
        ),
        # IDs that are not user IDs of this deployment.
        _approval(
            organization,
            principal={"kind": "runtime", "user_id": "user-7"},
            status="denied",
            decided_by="console-actor",
            decided_at="2026-12-12T10:01:00Z",
        ),
        _approval(
            organization,
            status="denied",
            decided_by=str(legacy.pk),
            decided_at="2026-12-12T10:01:00Z",
        ),
    ]
    reply = (200, {"approvals": rows, "next_cursor": ""})
    with _gateway("mcp_approvals", returns=reply):
        response = auth_client.get(APPROVALS)
    assert _body(response, 200)["result"] == [
        _named(
            rows[0],
            requested_by={"key_name": "Shop agent key", "key_owner": "Ada Lovelace"},
            decided_by_name="Grace Hopper",
        ),
        _named(
            rows[1],
            requested_by={"user_name": "Grace Hopper"},
            decided_by_name=user.name,
        ),
        _named(rows[2]),
        _named(rows[3]),
        _named(rows[4]),
        _named(
            rows[5],
            requested_by={"key_name": "Shop agent key", "key_owner": "Ada Lovelace"},
            decided_by_name="Lin Legacy",
        ),
    ]


def test_approvals_list_does_not_take_names_from_the_gateway(
    auth_client, organization
):
    row = _approval(
        organization,
        requested_by={"key_name": "Spoofed"},
        decided_by_name="Spoofed",
    )
    with _gateway("mcp_approvals", returns=(200, {"approvals": [row]})):
        response = auth_client.get(APPROVALS)
    assert _body(response, 200)["result"][0]["requested_by"] == {}
    assert response.json()["result"][0]["decided_by_name"] is None


def test_approvals_list_refuses_a_former_member(role_client):
    client, _ = role_client(OrganizationRoles.ADMIN, Level.ADMIN, active=False)
    with _gateway("mcp_approvals", returns=(200, {"approvals": []})) as approvals:
        response = client.get(APPROVALS)
    assert _body(response, 403)["detail"] == MEMBERSHIP_REQUIRED
    approvals.assert_not_called()


@pytest.mark.parametrize(
    ("query", "details"),
    [
        ({"org_id": "other"}, {"org_id": ["Unknown field."]}),
        ({"page": "2"}, {"page": ["Unknown field."]}),
    ],
)
def test_approvals_list_refuses_unknown_query_fields(query, details, auth_client):
    with _gateway("mcp_approvals", returns=(200, {"approvals": []})) as approvals:
        response = auth_client.get(APPROVALS, query)
    assert _body(response, 400)["details"] == details
    approvals.assert_not_called()


@pytest.mark.parametrize(
    "query", [{"status": "everything"}, {"limit": "0"}, {"limit": "1001"}]
)
def test_approvals_list_refuses_invalid_filters(query, auth_client):
    with _gateway("mcp_approvals", returns=(200, {"approvals": []})) as approvals:
        response = auth_client.get(APPROVALS, query)
    assert set(_body(response, 400)["details"]) == set(query)
    approvals.assert_not_called()


@pytest.mark.parametrize(
    ("reply", "status", "code"),
    [
        (
            (400, {"error": "invalid_approval_request"}),
            400,
            "invalid_approval_request",
        ),
        ((503, {"error": "approval_unavailable"}), 502, "approval_unavailable"),
        ((404, None), 502, "approval_unavailable"),
    ],
)
def test_approvals_list_maps_gateway_errors(reply, status, code, auth_client):
    with _gateway("mcp_approvals", returns=reply) as approvals:
        response = auth_client.get(APPROVALS, {"cursor": "stale"})
    assert _body(response, status)["code"] == code
    approvals.assert_called_once()


def test_approvals_list_without_a_gateway_reply_is_502(auth_client):
    error = GatewayClientError("failed", status_code=504)
    with _gateway("mcp_approvals", raises=error):
        response = auth_client.get(APPROVALS)
    assert _body(response, 502)["code"] == "approval_unavailable"


# --- Approval decision -----------------------------------------------------


@pytest.mark.parametrize("role", ["owner", "admin"])
def test_decision_approves_with_the_shown_arguments(
    role, auth_client, user, organization, role_client
):
    client, actor = (
        (auth_client, user)
        if role == "owner"
        else role_client(OrganizationRoles.ADMIN, Level.ADMIN)
    )
    decided = _approval(
        organization,
        status="approved",
        decided_by=str(actor.pk),
        decided_at="2026-12-12T10:01:00Z",
    )
    with _gateway("mcp_approval_decision", returns=(200, decided)) as decide:
        response = client.post(
            DECISION,
            {"decision": "approve", "args_hash": ARGS_HASH.upper()},
            format="json",
        )
    assert _body(response, 200) == {
        "status": True,
        "result": _named(decided, decided_by_name=actor.name),
    }
    assert response["Cache-Control"] == "no-store"
    _, org_id, approval_id, decision = decide.call_args.args
    assert (org_id, approval_id, decision) == (
        str(organization.id),
        APPROVAL_ID,
        "approve",
    )
    assert decide.call_args.kwargs == {"actor": str(actor.pk), "args_hash": ARGS_HASH}


def test_decision_denies_without_arguments(auth_client, user, organization):
    denied = _approval(organization, status="denied", decided_by=str(user.pk))
    with _gateway("mcp_approval_decision", returns=(200, denied)) as decide:
        response = auth_client.post(DECISION, {"decision": "deny"}, format="json")
    assert _body(response, 200)["result"]["status"] == "denied"
    assert decide.call_args.kwargs == {"actor": str(user.pk), "args_hash": ""}


@pytest.mark.parametrize(
    ("role", "level"),
    [
        (OrganizationRoles.MEMBER, Level.MEMBER),
        (OrganizationRoles.MEMBER_VIEW_ONLY, Level.VIEWER),
    ],
)
def test_decision_refuses_members_and_viewers(role, level, role_client):
    client, _ = role_client(role, level)
    with _gateway("mcp_approval_decision", returns=(200, {})) as decide:
        response = client.post(DECISION, {"decision": "deny"}, format="json")
    assert _body(response, 403)["detail"] == GATEWAY_ADMIN_MESSAGE
    decide.assert_not_called()


def test_decision_refuses_an_organization_api_key(user, organization):
    request = APIRequestFactory().post(DECISION, {"decision": "deny"}, format="json")
    request.organization = organization
    request.org_api_key = object()
    force_authenticate(request, user=user)
    with _gateway("mcp_approval_decision", returns=(200, {})) as decide:
        response = MCPApprovalDecisionView.as_view()(request, approval_id=APPROVAL_ID)
    assert response.status_code == 403
    assert response.data["detail"] == DECISION_NEEDS_SIGN_IN
    decide.assert_not_called()


def test_decision_on_another_organizations_approval_is_not_found(
    auth_client, organization
):
    # The gateway opens the sealed approval ID with the caller's org and
    # answers 404 when the approval belongs to another org.
    reply = (404, {"error": "approval_not_found"})
    with _gateway("mcp_approval_decision", returns=reply) as decide:
        response = auth_client.post(DECISION, {"decision": "deny"}, format="json")
    assert _body(response, 404)["code"] == "not_found"
    assert decide.call_args.args[1] == str(organization.id)


@pytest.mark.parametrize(
    ("payload", "details"),
    [
        (
            {"decision": "deny", "org_id": "other"},
            {"org_id": ["Unknown field."]},
        ),
        ({"decision": "deny", "note": "ok"}, {"note": ["Unknown field."]}),
    ],
)
def test_decision_refuses_unknown_fields(payload, details, auth_client):
    with _gateway("mcp_approval_decision", returns=(200, {})) as decide:
        response = auth_client.post(DECISION, payload, format="json")
    assert _body(response, 400)["details"] == details
    decide.assert_not_called()


@pytest.mark.parametrize(
    "payload",
    [
        {"decision": "approve"},
        {"decision": "approve", "args_hash": "not-a-hash"},
        {"decision": "deny", "args_hash": "ab" * 31},
        {"decision": "maybe"},
    ],
)
def test_decision_refuses_an_invalid_body(payload, auth_client):
    with _gateway("mcp_approval_decision", returns=(200, {})) as decide:
        response = auth_client.post(DECISION, payload, format="json")
    _body(response, 400)
    decide.assert_not_called()


def test_decision_on_a_malformed_approval_id_is_not_found(auth_client):
    with _gateway("mcp_approval_decision", returns=(200, {})) as decide:
        response = auth_client.post(
            f"{APPROVALS}a.b/decision/", {"decision": "deny"}, format="json"
        )
    assert _body(response, 404)["message"] == APPROVAL_NOT_FOUND
    decide.assert_not_called()


@pytest.mark.parametrize(
    ("reply", "status", "code"),
    [
        ((409, {"error": "approval_not_pending"}), 409, "approval_not_pending"),
        ((409, {"error": "approval_args_stale"}), 409, "approval_args_stale"),
        (
            (409, {"error": "approval_args_not_shown"}),
            409,
            "approval_args_not_shown",
        ),
        (
            (400, {"error": "invalid_approval_request"}),
            400,
            "invalid_approval_request",
        ),
        ((404, None), 502, "approval_unavailable"),
        ((503, {"error": "approval_unavailable"}), 502, "approval_unavailable"),
    ],
)
def test_decision_maps_gateway_errors(reply, status, code, auth_client):
    with _gateway("mcp_approval_decision", returns=reply) as decide:
        response = auth_client.post(
            DECISION, {"decision": "approve", "args_hash": ARGS_HASH}, format="json"
        )
    assert _body(response, status)["code"] == code
    decide.assert_called_once()


def test_decision_without_a_gateway_reply_is_502(auth_client):
    error = GatewayClientError("failed", status_code=502)
    with _gateway("mcp_approval_decision", raises=error):
        response = auth_client.post(DECISION, {"decision": "deny"}, format="json")
    assert _body(response, 502)["code"] == "approval_unavailable"


# --- Probe -----------------------------------------------------------------


@pytest.mark.parametrize("role", ["owner", "admin"])
def test_probe_returns_the_gateway_result(
    role, auth_client, organization, role_client, public_dns
):
    client = (
        auth_client
        if role == "owner"
        else role_client(OrganizationRoles.ADMIN, Level.ADMIN)[0]
    )
    payload = {
        "url": "https://mcp.example.test/mcp",
        "transport": "http",
        "auth": {"type": "api_key", "header": "X-API-Key", "value": "typed-key"},
        "catalog_ref": "github/composio@1",
        "part_values": {"org": "acme"},
    }
    with _gateway("mcp_probe", returns=(200, PROBE_RESULT)) as probe:
        response = client.post(PROBE, payload, format="json")
    assert _body(response, 200) == {"status": True, "result": PROBE_RESULT}
    assert response["Cache-Control"] == "no-store"
    _, org_id, sent = probe.call_args.args
    assert org_id == str(organization.id)
    assert sent == payload


@pytest.mark.parametrize(
    ("role", "level"),
    [
        (OrganizationRoles.MEMBER, Level.MEMBER),
        (OrganizationRoles.MEMBER_VIEW_ONLY, Level.VIEWER),
    ],
)
def test_probe_refuses_members_and_viewers(role, level, role_client, public_dns):
    client, _ = role_client(role, level)
    with _gateway("mcp_probe", returns=(200, PROBE_RESULT)) as probe:
        response = client.post(
            PROBE, {"url": "https://mcp.example.test/mcp"}, format="json"
        )
    assert _body(response, 403)["detail"] == GATEWAY_ADMIN_MESSAGE
    assert response["Cache-Control"] == "no-store"
    probe.assert_not_called()


@pytest.mark.parametrize(
    ("payload", "details"),
    [
        (
            {"url": "https://mcp.example.test/mcp", "org_id": "other"},
            {"org_id": ["Unknown field."]},
        ),
        (
            {"url": "https://mcp.example.test/mcp", "headers": {"X-A": "b"}},
            {"headers": ["Unknown field."]},
        ),
    ],
)
def test_probe_refuses_unknown_fields(payload, details, auth_client, public_dns):
    with _gateway("mcp_probe", returns=(200, PROBE_RESULT)) as probe:
        response = auth_client.post(PROBE, payload, format="json")
    assert _body(response, 400)["details"] == details
    probe.assert_not_called()


def test_probe_refuses_unknown_auth_fields(auth_client, public_dns):
    payload = {
        "url": "https://mcp.example.test/mcp",
        "auth": {"type": "bearer", "value": "typed", "egress": "any"},
    }
    with _gateway("mcp_probe", returns=(200, PROBE_RESULT)) as probe:
        response = auth_client.post(PROBE, payload, format="json")
    assert "auth" in _body(response, 400)["details"]
    probe.assert_not_called()


def test_probe_sends_only_the_callers_organization(
    auth_client, organization, public_dns
):
    other = Organization.objects.create(name="Other MCP Org")
    with _gateway("mcp_probe", returns=(200, PROBE_RESULT)) as probe:
        _body(
            auth_client.post(
                PROBE, {"url": "https://mcp.example.test/mcp"}, format="json"
            ),
            200,
        )
    _, org_id, sent = probe.call_args.args
    assert org_id == str(organization.id) != str(other.id)
    assert "org_id" not in sent


def _probe_url(client, url):
    return client.post(PROBE, {"url": url}, format="json")


@pytest.mark.parametrize(
    "url",
    [
        "http://169.254.169.254/latest/meta-data/",
        "http://[fd00:ec2::254]/latest/meta-data/",
        "http://metadata.google.internal/mcp",
        "file:///etc/passwd",
        "https://mcp.example.test:6379/mcp",
        "http://127.0.0.1:6379/mcp",
    ],
)
def test_probe_refuses_an_unsafe_url_whatever_the_deployment_lists(
    url, auth_client, monkeypatch, public_dns
):
    listed = "127.0.0.0/8,169.254.0.0/16,fd00::/8,metadata.google.internal"
    monkeypatch.setenv(PRIVATE_ALLOW_ENV, listed)
    with _gateway("mcp_probe", returns=(200, PROBE_RESULT)) as probe:
        response = _probe_url(auth_client, url)
    body = _body(response, 400)
    assert (body["code"], body["message"]) == (
        "mcp_probe_url_refused",
        PROBE_URL_REFUSED,
    )
    assert response["Cache-Control"] == "no-store"
    probe.assert_not_called()


def test_probe_allows_loopback_only_when_the_deployment_lists_it(
    auth_client, monkeypatch
):
    # A local mock MCP server, listed with its port.
    monkeypatch.delenv(PRIVATE_ALLOW_ENV, raising=False)
    with _gateway("mcp_probe", returns=(200, PROBE_RESULT)) as probe:
        refused = _probe_url(auth_client, "http://127.0.0.1:8080/mcp")
        assert _body(refused, 400)["code"] == "mcp_probe_url_refused"
        probe.assert_not_called()

        monkeypatch.setenv(PRIVATE_ALLOW_ENV, "127.0.0.1:8080")
        _body(_probe_url(auth_client, "http://127.0.0.1:8080/mcp"), 200)
        other_port = _probe_url(auth_client, "http://127.0.0.1:8081/mcp")
        assert _body(other_port, 400)["code"] == "mcp_probe_url_refused"
    assert probe.call_count == 1
    assert probe.call_args.args[2]["url"] == "http://127.0.0.1:8080/mcp"


def test_probe_allows_a_private_url_only_when_the_deployment_does(
    auth_client, monkeypatch
):
    payload = {"url": "http://10.1.2.3:9000/mcp"}
    monkeypatch.delenv(PRIVATE_ALLOW_ENV, raising=False)
    with _gateway("mcp_probe", returns=(200, PROBE_RESULT)) as probe:
        refused = auth_client.post(PROBE, payload, format="json")
        assert _body(refused, 400)["code"] == "mcp_probe_url_refused"
        probe.assert_not_called()

        monkeypatch.setenv(PRIVATE_ALLOW_ENV, "10.0.0.0/8")
        _body(auth_client.post(PROBE, payload, format="json"), 200)
    probe.assert_called_once()


@pytest.mark.parametrize(
    ("url", "allowed"),
    [
        ("http://10.1.2.3:9000/mcp", True),
        ("http://10.1.2.4:9000/mcp", False),
        ("http://192.168.1.10/mcp", False),
        ("http://172.16.0.5/mcp", False),
        ("http://[::1]/mcp", False),
    ],
)
def test_probe_opens_only_the_listed_entry(url, allowed, auth_client, monkeypatch):
    monkeypatch.setenv(PRIVATE_ALLOW_ENV, "10.1.2.3")
    with _gateway("mcp_probe", returns=(200, PROBE_RESULT)) as probe:
        response = _probe_url(auth_client, url)
    if allowed:
        _body(response, 200)
        probe.assert_called_once()
    else:
        assert _body(response, 400)["code"] == "mcp_probe_url_refused"
        probe.assert_not_called()


def test_probe_matches_a_listed_host_name_by_name_not_address(
    auth_client, monkeypatch, public_dns
):
    monkeypatch.setenv(PRIVATE_ALLOW_ENV, PRIVATE_HOST)
    with _gateway("mcp_probe", returns=(200, PROBE_RESULT)) as probe:
        _body(_probe_url(auth_client, f"http://{PRIVATE_HOST}/mcp"), 200)
        by_address = _probe_url(auth_client, f"http://{PRIVATE_HOST_ADDRESS}/mcp")
        assert _body(by_address, 400)["code"] == "mcp_probe_url_refused"
    probe.assert_called_once()


def test_probe_leaves_a_host_that_does_not_resolve_to_the_gateway(
    auth_client, public_dns
):
    url = f"https://{UNRESOLVED_HOST}/mcp"
    with _gateway("mcp_probe", returns=(200, PROBE_RESULT)) as probe:
        _body(_probe_url(auth_client, url), 200)
    assert probe.call_args.args[2] == {"url": url}


@pytest.mark.parametrize("credential_id", [str(uuid.uuid4()), None, ""])
def test_probe_refuses_a_stored_credential(credential_id, auth_client, public_dns):
    payload = {"url": "https://mcp.example.test/mcp", "credential_id": credential_id}
    with _gateway("mcp_probe", returns=(200, PROBE_RESULT)) as probe:
        response = auth_client.post(PROBE, payload, format="json")
    body = _body(response, 400)
    assert body["code"] == "mcp_credential_unavailable"
    assert body["message"] == CREDENTIAL_ID_REFUSED
    probe.assert_not_called()


@pytest.mark.parametrize(
    ("reply", "status", "code"),
    [
        (
            (
                400,
                {
                    "error": "invalid_probe_request",
                    "message": "auth.header is not a header a credential may use",
                },
            ),
            400,
            "invalid_probe_request",
        ),
        ((401, {"error": "unauthorized"}), 502, "gateway_unavailable"),
        ((404, None), 502, "gateway_unavailable"),
        ((200, None), 502, "gateway_unavailable"),
    ],
)
def test_probe_maps_gateway_errors(reply, status, code, auth_client, public_dns):
    with _gateway("mcp_probe", returns=reply) as probe:
        response = auth_client.post(
            PROBE, {"url": "https://mcp.example.test/mcp"}, format="json"
        )
    body = _body(response, status)
    assert body["code"] == code
    if status == 400:
        assert body["message"] == PROBE_REFUSED
        assert reply[1]["message"] not in response.content.decode()
    assert response["Cache-Control"] == "no-store"
    probe.assert_called_once()


def test_probe_without_a_gateway_reply_is_502(auth_client, public_dns):
    error = GatewayClientError("timed out", status_code=504)
    with _gateway("mcp_probe", raises=error):
        response = auth_client.post(
            PROBE, {"url": "https://mcp.example.test/mcp"}, format="json"
        )
    assert _body(response, 502)["code"] == "gateway_unavailable"


def test_probe_is_limited_per_organization(auth_client, public_dns):
    allowed = int(PROBE_RATE.split("/")[0])
    payload = {"url": "https://mcp.example.test/mcp"}
    with _gateway("mcp_probe", returns=(200, PROBE_RESULT)) as probe:
        for _ in range(allowed):
            _body(auth_client.post(PROBE, payload, format="json"), 200)
        limited = auth_client.post(PROBE, payload, format="json")
    _body(limited, 429)
    assert limited["Cache-Control"] == "no-store"
    assert probe.call_count == allowed


# --- GatewayClient --------------------------------------------------------


def _recording_client(reply):
    real_client = httpx.Client  # bound before the patch below replaces it
    sent = []

    def record(request):
        sent.append(request)
        return reply

    opened = []

    def open_client(**kwargs):
        opened.append(kwargs)
        return real_client(transport=httpx.MockTransport(record))

    client_patch = patch(
        "agentcc.services.gateway_client.httpx.Client", side_effect=open_client
    )
    return sent, opened, client_patch


def test_client_served_tools_sends_only_given_filters():
    sent, _, client_patch = _recording_client(httpx.Response(200, json={"tools": []}))
    with client_patch:
        result = GatewayClient("http://gw", "token").mcp_served_tools(
            "org-1", vs="", key_id="key-1"
        )
    assert result == (200, {"tools": []})
    [request] = sent
    assert request.method == "GET"
    assert request.url.path == "/-/mcp/served-tools"
    assert dict(request.url.params) == {"org_id": "org-1", "key_id": "key-1"}
    assert request.headers["Authorization"] == "Bearer token"


def test_client_approvals_sends_the_page_parameters():
    sent, _, client_patch = _recording_client(
        httpx.Response(200, json={"approvals": []})
    )
    with client_patch:
        GatewayClient("http://gw").mcp_approvals("org-1", cursor="c", limit=25)
    assert dict(sent[0].url.params) == {"org_id": "org-1", "cursor": "c", "limit": "25"}


def test_client_decision_quotes_the_approval_id_and_names_the_actor():
    sent, _, client_patch = _recording_client(
        httpx.Response(409, json={"error": "approval_not_pending"})
    )
    with client_patch:
        status, body = GatewayClient("http://gw").mcp_approval_decision(
            "org-1", "a/b?c", "approve", actor="7", args_hash=ARGS_HASH
        )
    assert (status, gateway_error_code(body)) == (409, "approval_not_pending")
    [request] = sent
    assert request.url.raw_path == b"/-/mcp/approvals/a%2Fb%3Fc/decision"
    assert httpx.Response(200, content=request.content).json() == {
        "org_id": "org-1",
        "decision": "approve",
        "actor": "7",
        "args_hash": ARGS_HASH,
    }


def test_client_probe_names_the_organization_last_and_waits_for_the_probe():
    sent, opened, client_patch = _recording_client(
        httpx.Response(200, json=PROBE_RESULT)
    )
    with client_patch:
        GatewayClient("http://gw").mcp_probe(
            "org-1", {"url": "https://mcp.example.test", "org_id": "other"}
        )
    assert httpx.Response(200, content=sent[0].content).json() == {
        "url": "https://mcp.example.test",
        "org_id": "org-1",
    }
    assert opened == [{"timeout": MCP_PROBE_TIMEOUT}]


def test_client_raises_when_the_gateway_does_not_answer():
    def refuse(request):
        raise httpx.ConnectError("refused", request=request)

    with (
        patch(
            "agentcc.services.gateway_client.httpx.Client",
            return_value=httpx.Client(transport=httpx.MockTransport(refuse)),
        ),
        pytest.raises(GatewayClientError) as raised,
    ):
        GatewayClient("http://gw").mcp_served_tools("org-1")
    assert raised.value.status_code == 502


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({"error": "approval_not_found"}, "approval_not_found"),
        ({"error": {"code": "server_not_found", "message": "x"}}, "server_not_found"),
        ({"ok": True}, ""),
        (None, ""),
        ([1], ""),
    ],
)
def test_gateway_error_code(body, code):
    assert gateway_error_code(body) == code
