"""Tests for org-scoped MCP resource read and prompt render admin endpoints."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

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
    view._current_org = MagicMock(return_value=org)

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
    with patch("agentcc.views.gateway.get_gateway_client", return_value=mock_client):
        resp = view.read_mcp_resource(req_read, pk="gw-1")
    assert resp.status_code == 200
    assert resp.data["result"]["contents"][0]["text"] == "hello"
    mock_client.mcp_read_resource.assert_called_once_with("org-42", "file:///readme.md")

    req_prompt = SimpleNamespace(
        method="POST",
        data={"name": "greet", "arguments": {"who": "Bob"}},
        query_params={},
    )
    with patch("agentcc.views.gateway.get_gateway_client", return_value=mock_client):
        resp = view.get_mcp_prompt(req_prompt, pk="gw-1")
    assert resp.status_code == 200
    assert resp.data["result"]["messages"][0]["content"]["text"] == "Hi Bob"
    mock_client.mcp_get_prompt.assert_called_once_with(
        "org-42", "greet", {"who": "Bob"}
    )

    mock_client.mcp_read_resource.side_effect = GatewayClientError("resource not found")
    with patch("agentcc.views.gateway.get_gateway_client", return_value=mock_client):
        err_resp = view.read_mcp_resource(req_read, pk="gw-1")
    assert err_resp.status_code == 400
