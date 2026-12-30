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
        {
            "works": {},
            "down": {"url": "https://mcp.example.test/mcp"},
            "new": {},
            "unlisted": {},
        },
        {
            "org_enabled": True,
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
                    "last_error": "connect https://mcp.example.test: http 502",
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
            "last_error": "connect https://mcp.example.test: http 502",
        },
        {"id": "new", "status": "configured"},
        {"id": "unlisted", "status": "configured"},
    ]
    assert (result["tools"], result["resources"], result["prompts"]) == (3, 2, 1)


def test_without_the_gateways_answer_a_server_is_only_configured():
    result, _ = _status({"docs": {}}, GatewayClientError("down", status_code=503))
    assert result["servers"] == [{"id": "docs", "status": "configured"}]
    assert result["tools"] == 0


def test_a_gateway_that_answers_for_the_operator_says_nothing_of_an_organization():
    servers = [{"server_id": "docs", "healthy": True, "tool_count": 9}]
    result, _ = _status({"docs": {}}, {"servers": servers, "tools": 9})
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
AT = "https://mcp.example.test"
IN_PATH = f"{AT}/api/mcp/s/{KEY}/mcp"
SAID = f"unknown key {KEY}, {KEY[:12]}, {KEY.upper()} at /s/{KEY}/mcp"
OLDER = 'connect mcp server "docs": '
SIGN_IN = (
    "not connected: the organization's account is not signed in;"
    " an Owner or Admin signs it in"
)
SIGN_IN_AGAIN = (
    "not connected: the organization's account must be signed in again;"
    " an Owner or Admin signs it in"
)
CONNECT = "Connect your account for this server to use its tools."
REPLACE_IT = (
    "An Owner or Admin can replace it in Connectors & MCP > Security & approvals > "
    "Credentials."
)
EGRESS = "egress refused: a loopback address, which is never reachable"


@pytest.mark.parametrize(
    "text",
    [
        f"initialize {AT}: http 401",
        f"tools/list {AT}: http 500",
        f"initialize {AT}: JSON-RPC error -32001",
        f"tools/list {AT}: JSON-RPC error",
        f"connect {AT}: connection refused",
        f"connect {AT}: certificate not accepted",
        f"connect {AT}: {EGRESS}",
        f"connect {AT}: failed",
        "refused by the gateway (connector_disabled)",
        SIGN_IN,
        SIGN_IN_AGAIN,
        CONNECT,
        f"This server refused its stored credential. {REPLACE_IT}",
        f"The gateway could not connect to this server with its stored credential. {REPLACE_IT}",
        f"This server has no stored credential. {REPLACE_IT.replace('replace it', 'add one')}",
        "The gateway has no connection to this server. The server may be down.",
        "This server was switched off or removed.",
        'config_invalid: server "docs": transport "ws" is not http or sse',
    ],
)
def test_the_gateways_own_words_are_shown_as_they_are(text):
    assert shown_error(text, IN_PATH) == text


@pytest.mark.parametrize(
    "text, shown",
    [
        (f"{OLDER}initialize: http 401: {SAID}", f"initialize {AT}: http 401"),
        (f"{OLDER}initialize: http 404: {SAID}", f"initialize {AT}: http 404"),
        (
            f"{OLDER}initialize: http 403: JSON-RPC error -32001: {SAID}",
            f"initialize {AT}: http 403",
        ),
        (f"{OLDER}initialize error: {SAID}", f"initialize {AT}: JSON-RPC error"),
        (f"tools/list: tools/list error: {SAID}", f"tools/list {AT}: JSON-RPC error"),
        (f"tools/list: http 500: {SAID}", f"tools/list {AT}: http 500"),
        (
            f'{OLDER}initialize: http request: Post "{IN_PATH}": dial tcp'
            " 192.0.2.7:443: connect: connection refused",
            f"initialize {AT}: connection refused",
        ),
        (
            f'{OLDER}initialize: http request: Post "{IN_PATH}": dial tcp:'
            " lookup mcp.example.test: no such host",
            f"initialize {AT}: no such host",
        ),
        (
            f'{OLDER}create transport: Get "{IN_PATH}": context deadline exceeded',
            f"connect {AT}: timed out",
        ),
        (
            f'{OLDER}initialize: http request: Post "{IN_PATH}": {EGRESS}',
            f"initialize {AT}: {EGRESS}",
        ),
        (
            f'{OLDER}create transport: HTTP+SSE stream: http 403, Content-Type "{KEY}"',
            f"connect {AT}: http 403",
        ),
        (
            f"{OLDER}create transport: HTTP+SSE endpoint on another origin ({KEY})",
            f"connect {AT}: failed",
        ),
        (
            f'{OLDER}initialize: the server chose protocol version "{KEY}", which the'
            " gateway does not speak",
            f"initialize {AT}: failed",
        ),
        (f"{CONNECT} [auth_required]", CONNECT),
        ("mcp upstream token refused: needs_reauth", SIGN_IN_AGAIN),
        (f"mcp upstream token refused: {KEY}", f"connect {AT}: failed"),
        ('built-in server "docs" is not registered', f"connect {AT}: failed"),
        (SAID, f"connect {AT}: failed"),
        (f"JSON-RPC error {KEY}", f"connect {AT}: failed"),
        (f"refused by the gateway ({KEY})", f"connect {AT}: failed"),
        (f"egress refused: a {KEY} address", f"connect {AT}: failed"),
        (
            f"config_invalid: url {IN_PATH} does not do",
            f"config_invalid: url {AT} does not do",
        ),
    ],
)
def test_nothing_that_the_server_wrote_is_shown(text, shown):
    assert shown_error(text, IN_PATH) == shown
    assert "SYNTH" not in shown.upper()


@pytest.mark.parametrize(
    "address, place",
    [
        ("https://mcp.example.test:8443/mcp", " https://mcp.example.test:8443"),
        (f"https://mcp.example.test/mcp?team={KEY}", f" {AT}"),
        (f"https://person:{KEY}@mcp.example.test/mcp", f" {AT}"),
        (f"https://{KEY}/x@mcp.example.test/mcp", ""),
        (f"https://[{KEY}/mcp", ""),
        (KEY, ""),
        (None, ""),
    ],
)
def test_an_error_names_the_scheme_and_host_of_the_address(address, place):
    assert shown_error("http 502: " + SAID, address) == f"connect{place}: http 502"


def test_a_list_of_servers_is_no_failure():
    result, asked = _status(["docs"])
    asked.assert_not_called()
    assert [row["status"] for row in result["servers"]] == ["configured"]


@pytest.mark.django_db
@pytest.mark.parametrize("role", ["viewer", "member", "admin"])
@pytest.mark.parametrize(
    "address, error, shown",
    [
        (
            f"{AT}/mcp",
            f"{OLDER}initialize: http 401: Authorization was Bearer {KEY}",
            f"initialize {AT}: http 401",
        ),
        (
            f"{AT}/mcp",
            f"{OLDER}initialize error: X-Api-Key was {KEY}",
            f"initialize {AT}: JSON-RPC error",
        ),
        (
            f"{AT}/s/{{token}}/mcp",
            f"{OLDER}initialize: http 404: no route /s/{KEY}/mcp",
            f"initialize {AT}: http 404",
        ),
        (
            f"https://person:{KEY}@mcp.example.test/mcp?key={KEY}",
            f"initialize {AT}: http 403",
            f"initialize {AT}: http 403",
        ),
    ],
    ids=["bearer", "header", "stored for the address", "a newer gateway"],
)
def test_no_member_reads_a_key_in_the_status(
    role, address, error, shown, organization, workspace
):
    from agentcc.models import AgentccOrgConfig
    from agentcc.tests.test_api_key_writer_permissions import _make_user
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles
    from tfc.tests.sign_in import password_sign_in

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
    row = {
        "server_id": "docs",
        "healthy": False,
        "tool_count": 0,
        "last_error": error,
    }
    answer = {"org_enabled": True, "servers": [row]}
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
    assert row["last_error"] == shown


def test_the_totals_and_the_default_access_are_passed_on():
    result, _ = _status(
        {"docs": {}},
        {"org_enabled": True, "servers": [], "sessions": 4, "access_default": "deny"},
    )
    assert result["sessions"] == 4
    assert result["access_default"] == "deny"
    assert "live_status_unavailable" not in result


@pytest.mark.parametrize(
    "error, unavailable",
    [
        (GatewayClientError("down", status_code=503), True),
        (GatewayClientError("down"), True),
        # Not loaded yet, which is no failure of the gateway.
        (GatewayClientError("no", status_code=404, error_code="org_not_found"), False),
        (GatewayClientError("no", status_code=404), True),
    ],
)
def test_an_answer_says_when_the_live_state_is_missing(error, unavailable):
    result, _ = _status({"docs": {}}, error)
    assert result.get("live_status_unavailable", False) is unavailable
    assert result["servers"] == [{"id": "docs", "status": "configured"}]
