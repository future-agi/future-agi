"""Tests for org-scoped MCP resource read and prompt render admin endpoints."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from accounts.permissions import RefusesSupportSession
from agentcc.permissions import IsOrgGatewayAdmin
from agentcc.services.gateway_client import GatewayClient, GatewayClientError
from agentcc.views.gateway import AgentccGatewayViewSet


def test_gateway_client_mcp_read_resource_and_get_prompt():
    client = GatewayClient(base_url="http://gateway.test", admin_token="tok")
    with patch.object(
        client,
        "_request",
        return_value={"contents": [{"uri": "file:///a", "text": "hi"}]},
    ) as req:
        res = client.mcp_read_resource("org-1", "file:///a")
    assert res["contents"][0]["text"] == "hi"
    req.assert_called_once_with(
        "POST",
        "/-/mcp/resources/read",
        json_body={"org_id": "org-1", "uri": "file:///a"},
    )

    with patch.object(
        client,
        "_request",
        return_value={"messages": [{"role": "user", "content": {"text": "hi"}}]},
    ) as req:
        res = client.mcp_get_prompt("org-1", "greet", {"who": "Alice"})
    assert res["messages"][0]["role"] == "user"
    req.assert_called_once_with(
        "POST",
        "/-/mcp/prompts/get",
        json_body={"org_id": "org-1", "name": "greet", "arguments": {"who": "Alice"}},
    )


def test_gateway_view_read_mcp_resource_and_get_prompt_org_scoped():
    view = AgentccGatewayViewSet()
    org = SimpleNamespace(id="org-42")

    mock_client = MagicMock()
    mock_client.mcp_read_resource.return_value = {
        "contents": [{"uri": "file:///readme.md", "text": "hello"}]
    }
    mock_client.mcp_get_prompt.return_value = {
        "description": "Rendered",
        "messages": [{"role": "user", "content": {"type": "text", "text": "Hi Bob"}}],
    }

    req_read = SimpleNamespace(
        method="POST", data={"uri": "file:///readme.md"}, query_params={}
    )
    req_prompt = SimpleNamespace(
        method="POST",
        data={"name": "greet", "arguments": {"who": "Bob"}},
        query_params={},
    )
    blank_uri_req = SimpleNamespace(method="POST", data={"uri": "   "}, query_params={})
    blank_prompt_req = SimpleNamespace(
        method="POST", data={"name": "   ", "arguments": {}}, query_params={}
    )

    with (
        patch.object(view, "_current_org", return_value=org),
        patch.object(view, "_is_org_admin_or_owner", return_value=True),
        patch("agentcc.views.gateway.mcp_admin.item_virtual_server", return_value=None),
    ):
        with patch(
            "agentcc.views.gateway.get_gateway_client", return_value=mock_client
        ):
            resp = view.read_mcp_resource(req_read, pk="gw-1")
        assert resp.status_code == 200
        assert resp.data["result"]["contents"][0]["text"] == "hello"
        mock_client.mcp_read_resource.assert_called_once_with(
            "org-42", "file:///readme.md", None
        )

        with patch(
            "agentcc.views.gateway.get_gateway_client", return_value=mock_client
        ):
            resp = view.get_mcp_prompt(req_prompt, pk="gw-1")
        assert resp.status_code == 200
        assert resp.data["result"]["messages"][0]["content"]["text"] == "Hi Bob"
        mock_client.mcp_get_prompt.assert_called_once_with(
            "org-42", "greet", {"who": "Bob"}, None
        )

        # As the lists answer: no internal address, and the status says what it is.
        away = "Cannot connect to gateway at http://gateway-host:8080/-/mcp: refused"
        for error, status in (
            (GatewayClientError(away), 503),
            (GatewayClientError(away, status_code=500), 503),
            (GatewayClientError(away, status_code=400), 502),
            (GatewayClientError(away, status_code=404), 404),
            (
                GatewayClientError(away, status_code=404, error_code="org_not_found"),
                404,
            ),
        ):
            mock_client.mcp_read_resource.side_effect = error
            mock_client.mcp_get_prompt.side_effect = error
            with patch(
                "agentcc.views.gateway.get_gateway_client", return_value=mock_client
            ):
                for answer in (
                    view.read_mcp_resource(req_read, pk="gw-1"),
                    view.get_mcp_prompt(req_prompt, pk="gw-1"),
                ):
                    assert answer.status_code == status
                    assert "gateway-host" not in str(answer.data)

        with patch("agentcc.views.gateway.get_gateway_client") as mock_get_client:
            assert view.read_mcp_resource(blank_uri_req, pk="gw-1").status_code == 400
            assert view.get_mcp_prompt(blank_prompt_req, pk="gw-1").status_code == 400
            mock_get_client.assert_not_called()


def test_mcp_resource_read_and_prompt_get_enforce_admin_and_refuse_support_and_workspace_keys():
    for action_name in ("read_mcp_resource", "get_mcp_prompt"):
        view = AgentccGatewayViewSet()
        view.action = action_name
        perm_types = {type(p) for p in view.get_permissions()}
        assert IsOrgGatewayAdmin in perm_types
        assert RefusesSupportSession in perm_types

    org = SimpleNamespace(id="org-42")
    member_user = SimpleNamespace(get_organization_role=lambda _o: "member")
    admin_user = SimpleNamespace(get_organization_role=lambda _o: "admin")

    for label, target_org, user, ws_bound in (
        ("non-admin member", org, member_user, False),
        ("workspace-bound key", org, admin_user, True),
        ("missing organization", None, admin_user, False),
    ):
        view = AgentccGatewayViewSet()
        req_read = SimpleNamespace(
            method="POST",
            user=user,
            organization=target_org,
            data={"uri": "file:///readme.md"},
            query_params={},
        )
        req_prompt = SimpleNamespace(
            method="POST",
            user=user,
            organization=target_org,
            data={"name": "greet", "arguments": {}},
            query_params={},
        )
        with (
            patch.object(view, "_current_org", return_value=target_org),
            patch(
                "agentcc.views.gateway._is_workspace_bound_key",
                return_value=ws_bound,
            ),
            patch("agentcc.views.gateway.get_gateway_client") as mock_get_client,
        ):
            r_read = view.read_mcp_resource(req_read, pk="gw-1")
            r_prompt = view.get_mcp_prompt(req_prompt, pk="gw-1")
            assert r_read.status_code == 403, f"{label} read_mcp_resource"
            assert r_prompt.status_code == 403, f"{label} get_mcp_prompt"
            mock_get_client.assert_not_called()


def _listed(kind, mcp, answer):
    view = AgentccGatewayViewSet()
    asked = MagicMock(side_effect=[answer])
    gateway = SimpleNamespace(**{f"mcp_{kind}": asked})
    config = SimpleNamespace(mcp=mcp) if mcp is not None else None
    with (
        patch.object(view, "_current_org", return_value=SimpleNamespace(id="org-1")),
        patch(
            "agentcc.views.gateway.AgentccOrgConfig.no_workspace_objects.filter",
            return_value=SimpleNamespace(first=lambda: config),
        ),
        patch("agentcc.views.gateway.get_gateway_client", return_value=gateway),
    ):
        return getattr(view, f"mcp_{kind}")(SimpleNamespace(), pk="default"), asked


@pytest.mark.parametrize("kind", ["resources", "prompts"])
def test_resources_and_prompts_are_the_gateways_for_this_organization(kind):
    mine, theirs = (
        {"name": "one", "server_id": "docs"},
        {"name": "two", "server_id": "of-the-operator"},
    )
    mcp = {"enabled": True, "servers": {"docs": {}}}
    response, asked = _listed(kind, mcp, {kind: [mine, theirs]})
    assert response.status_code == 200
    assert response.data["result"] == [mine]
    asked.assert_called_once_with("org-1")


@pytest.mark.parametrize("kind", ["resources", "prompts"])
@pytest.mark.parametrize(
    "mcp",
    [
        None,
        {"enabled": False, "servers": {"docs": {}}},
        {"enabled": True, "servers": {}},
    ],
    ids=["not configured", "off", "no server"],
)
def test_without_mcp_there_is_an_empty_list_and_no_request(kind, mcp):
    response, asked = _listed(kind, mcp, {kind: []})
    assert (response.status_code, response.data["result"]) == (200, [])
    asked.assert_not_called()


@pytest.mark.parametrize("kind", ["resources", "prompts"])
def test_a_gateway_that_fails_is_not_an_empty_list(kind):
    mcp = {"enabled": True, "servers": {"docs": {}}}
    response, _ = _listed(kind, mcp, GatewayClientError("down", status_code=500))
    assert response.status_code == 503
