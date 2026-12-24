"""The MCP status answer says how each server is, as the gateway reports it."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agentcc.services.gateway_client import GatewayClientError
from agentcc.services.mcp_server_health import reported_health, shown_error
from agentcc.views.gateway import AgentccGatewayViewSet

GET_STATUS = "agentcc.services.mcp_server_health.gateway_mcp_admin.get_status"
READ = "2026-12-01T10:00:00Z"


def _status(servers, answer=None, *, enabled=True, caps=None):
    """The view's answer for an organization with ``servers``, and the gateway mock."""
    view = AgentccGatewayViewSet()
    request = SimpleNamespace(organization=SimpleNamespace(id="org-1"))
    config = SimpleNamespace(mcp={"enabled": enabled, "servers": servers})
    with (
        patch.object(view, "_current_org", return_value=request.organization),
        patch(
            "agentcc.views.gateway.AgentccOrgConfig.no_workspace_objects.filter",
            return_value=SimpleNamespace(first=lambda: config),
        ),
        patch(
            "agentcc.views.gateway.probe_gateway_runtime_capabilities",
            return_value=caps or {"mcp_enabled": True},
        ),
        patch(GET_STATUS, side_effect=[answer]) as asked,
    ):
        response = view.mcp_status(request, pk="default")
    assert response.status_code == 200
    return response.data["result"], asked


def test_each_server_says_whether_it_works():
    result, asked = _status(
        {"works": {}, "down": {}, "new": {}, "unlisted": {}},
        {
            "servers": [
                {
                    "server_id": "works",
                    "healthy": True,
                    "tool_count": 3,
                    "last_error": None,
                    "last_refreshed_at": READ,
                },
                {
                    "server_id": "down",
                    "healthy": False,
                    "tool_count": 0,
                    "last_error": "connection refused",
                },
                {"server_id": "new", "healthy": False, "tool_count": 0},
                {"server_id": "of-the-operator", "healthy": True, "tool_count": 9},
            ],
            "tools": 3,
            "resources": 2,
            "prompts": 1,
        },
    )
    asked.assert_called_once_with("org-1", timeout=4.0)
    assert result["servers"] == [
        {
            "id": "works",
            "status": "configured",
            "healthy": True,
            "tool_count": 3,
            "last_refreshed_at": READ,
        },
        {
            "id": "down",
            "status": "configured",
            "healthy": False,
            "tool_count": 0,
            "last_error": "connection refused",
        },
        {"id": "new", "status": "configured"},
        {"id": "unlisted", "status": "configured"},
    ]
    assert (result["tools"], result["resources"], result["prompts"]) == (3, 2, 1)


def test_without_the_gateways_answer_a_server_is_only_configured():
    result, _ = _status({"docs": {}}, GatewayClientError("down", status_code=503))
    assert result["servers"] == [{"id": "docs", "status": "configured"}]
    assert result["tools"] == 0


@pytest.mark.parametrize(
    "case",
    [
        {"servers": {}},
        {"servers": {"docs": {}}, "enabled": False},
        {"servers": {"docs": {}}, "caps": {"mcp_enabled": False}},
        {"servers": {"docs": {}}, "caps": {"reason": "gateway_unreachable"}},
    ],
    ids=["no server", "off for the organization", "off", "unreachable"],
)
def test_the_gateway_is_asked_only_when_it_can_say_something(case):
    _, asked = _status(**case)
    asked.assert_not_called()


@pytest.mark.parametrize(
    "live, config, health",
    [
        ({"healthy": True, "last_error": "an earlier one"}, {}, True),
        ({"healthy": False, "last_error": "refused"}, {}, False),
        ({"healthy": False}, {}, None),
        ({"healthy": False, "last_refreshed_at": READ}, {}, False),
        (
            {"healthy": False, "last_refreshed_at": READ},
            {"credential": {"mode": "shared"}},
            False,
        ),
        *[
            (
                {"healthy": False, "last_refreshed_at": READ},
                {"credential_mode": mode},
                False,
            )
            for mode in ("exchange", "id_jag", "vendor_end_user")
        ],
        # Nobody uses it just now: a person's connection ends with their session.
        (
            {"healthy": False, "last_refreshed_at": READ},
            {"credential": {"mode": "per_user"}},
            None,
        ),
        (
            {"healthy": False, "last_refreshed_at": READ},
            {"credential_mode": "per_user"},
            None,
        ),
    ],
)
def test_reported_health(live, config, health):
    assert reported_health(live, config) is health


KEY = "SYNTHkey0123456789abcdef"
REFUSED = "dial tcp: connect: connection refused"


@pytest.mark.parametrize(
    "address",
    [
        f"https://mcp.example.test/api/mcp/s/{KEY}/mcp",
        f"https://mcp.example.test/mcp?team={KEY}",
        f"https://{KEY}@mcp.example.test/mcp",
        f"https://person:{KEY}@mcp.example.test/mcp",
    ],
    ids=["path", "query", "user", "password"],
)
@pytest.mark.parametrize(
    "text, shown",
    [
        ('Post "{address}": ' + REFUSED, 'Post "https://'),
        ("upstream returned 404: no route for {path}", "upstream returned 404: "),
        ("upstream returned 401: unknown key {key}", "upstream returned 401: "),
    ],
    ids=["the request", "the server names its path", "the server names the key"],
)
def test_an_error_does_not_show_the_key_of_an_address(address, text, shown):
    path = address.partition("mcp.example.test")[2]
    error = shown_error(text.format(address=address, path=path, key=KEY), address)
    assert KEY not in error
    assert error.startswith(shown)
    if REFUSED in text:
        assert error.endswith(REFUSED)


def test_an_error_keeps_the_host_and_what_happened():
    error = 'Post "https://mcp.example.test:8443/mcp": ' + REFUSED
    assert shown_error(error, "https://mcp.example.test:8443/mcp") == (
        'Post "https://mcp.example.test:8443": ' + REFUSED
    )
    assert shown_error("bad gateway", None) == "bad gateway"


def test_a_list_of_servers_is_no_failure():
    result, asked = _status(["docs"])
    asked.assert_not_called()
    assert [row["status"] for row in result["servers"]] == ["configured"]


@pytest.mark.django_db
@pytest.mark.parametrize("role", ["viewer", "member", "admin"])
@pytest.mark.parametrize(
    "address",
    [
        f"https://mcp.example.test/api/mcp/s/{KEY}/mcp",
        f"https://mcp.example.test/mcp?key={KEY}",
        f"https://person:{KEY}@mcp.example.test/mcp",
    ],
    ids=["path", "query", "password"],
)
def test_no_member_reads_a_key_in_the_status(role, address, organization, workspace):
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles
    from tfc.tests.sign_in import password_sign_in

    from agentcc.models import AgentccOrgConfig
    from agentcc.tests.test_api_key_writer_permissions import _make_user

    level, org_role = {
        "viewer": (Level.VIEWER, OrganizationRoles.MEMBER_VIEW_ONLY),
        "member": (Level.MEMBER, OrganizationRoles.MEMBER),
        "admin": (Level.ADMIN, OrganizationRoles.ADMIN),
    }[role]
    actor = _make_user(
        organization,
        org_level=level,
        org_role=org_role,
        workspace=workspace,
        ws_level=Level.WORKSPACE_MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
    )
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=True,
        mcp={"enabled": True, "servers": {"docs": {"url": address}}},
    )
    answer = {
        "servers": [
            {
                "server_id": "docs",
                "healthy": False,
                "tool_count": 0,
                "last_error": f'Post "{address}": {REFUSED}',
            }
        ]
    }
    with (
        patch(
            "agentcc.views.gateway.probe_gateway_runtime_capabilities",
            return_value={"mcp_enabled": True},
        ),
        patch(GET_STATUS, return_value=answer),
    ):
        response = password_sign_in(actor, workspace).get(
            "/agentcc/gateways/default/mcp-status/"
        )
    assert response.status_code == 200, response.content
    assert KEY not in response.content.decode()
    row = response.json()["result"]["servers"][0]
    assert row["healthy"] is False
    assert row["last_error"].endswith(REFUSED)
