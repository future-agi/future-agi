"""The MCP status answer says how each server is, as the gateway reports it."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agentcc.services.gateway_client import GatewayClientError
from agentcc.services.mcp_server_health import reported_health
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
    asked.assert_called_once_with("org-1")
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
