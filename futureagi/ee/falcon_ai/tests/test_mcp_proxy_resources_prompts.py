"""Tests for external MCP resource and prompt inspection in MCPConnectorProxy."""

import json
from types import SimpleNamespace

import httpx
import pytest
from asgiref.sync import async_to_sync

from ee.falcon_ai import outbound
from ee.falcon_ai.mcp_proxy import NOT_A_CONNECTOR, MCPConnectorProxy

SERVER_URL = "https://mcp.example.com/mcp"


def _connector(**overrides):
    data = {
        "id": None,
        "name": "External MCP",
        "server_url": SERVER_URL,
        "transport": "streamable_http",
        "auth_type": "none",
    }
    data.update(overrides)
    return SimpleNamespace(**data)


@pytest.fixture
def mock_mcp_server(monkeypatch):
    state = SimpleNamespace(
        requests=[],
        resources_pages={
            None: ([{"uri": "file:///a.txt", "name": "a"}], "r2"),
            "r2": ([{"uri": "file:///b.txt", "name": "b"}], None),
        },
        templates=[{"uriTemplate": "file:///{path}", "name": "file"}],
        prompts_pages={
            None: ([{"name": "summarize"}], "p2"),
            "p2": ([{"name": "classify"}], None),
        },
        rpc_error=None,
        non_connector_body=None,
    )

    def handler(request):
        body = json.loads(request.content or b"{}")
        state.requests.append(body)
        if state.non_connector_body is not None:
            return httpx.Response(200, json=state.non_connector_body)
        if state.rpc_error is not None:
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": body.get("id"), "error": state.rpc_error},
            )
        method = body.get("method")
        params = body.get("params") or {}
        if method == "resources/list":
            items, next_cursor = state.resources_pages[params.get("cursor")]
            result = {"resources": items}
            if next_cursor:
                result["nextCursor"] = next_cursor
        elif method == "resources/templates/list":
            result = {"resourceTemplates": state.templates}
        elif method == "resources/read":
            result = {
                "contents": [
                    {
                        "uri": params.get("uri"),
                        "mimeType": "text/plain",
                        "text": f"content for {params.get('uri')}",
                    }
                ]
            }
        elif method == "prompts/list":
            items, next_cursor = state.prompts_pages[params.get("cursor")]
            result = {"prompts": items}
            if next_cursor:
                result["nextCursor"] = next_cursor
        elif method == "prompts/get":
            args = params.get("arguments") or {}
            result = {
                "description": f"Rendered {params.get('name')}",
                "messages": [
                    {
                        "role": "user",
                        "content": {
                            "type": "text",
                            "text": f"Topic: {args.get('topic', '')}",
                        },
                    }
                ],
            }
        else:
            result = {}
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": body.get("id"), "result": result}
        )

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(MCPConnectorProxy, "_session_cache", {})
    monkeypatch.setattr(
        outbound, "client", lambda timeout: httpx.Client(transport=transport)
    )
    monkeypatch.setattr(
        outbound,
        "async_client",
        lambda timeout: httpx.AsyncClient(transport=transport),
    )
    return state


def test_list_and_read_resources_sync_and_async(mock_mcp_server):
    proxy = MCPConnectorProxy()
    connector = _connector()

    listed = proxy.list_resources_sync(connector)
    assert listed["success"] is True
    assert listed["count"] == 2
    assert [r["uri"] for r in listed["resources"]] == ["file:///a.txt", "file:///b.txt"]

    templates = proxy.list_resource_templates_sync(connector)
    assert templates == {
        "success": True,
        "resource_templates": [{"uriTemplate": "file:///{path}", "name": "file"}],
        "count": 1,
    }

    read_sync = proxy.read_resource_sync(connector, "file:///a.txt")
    read_async = async_to_sync(proxy.read_resource)(connector, "file:///a.txt")
    assert read_sync == {
        "success": True,
        "contents": [
            {
                "uri": "file:///a.txt",
                "mimeType": "text/plain",
                "text": "content for file:///a.txt",
            }
        ],
    }
    assert read_async == read_sync


def test_list_and_get_prompts_sync_and_async(mock_mcp_server):
    proxy = MCPConnectorProxy()
    connector = _connector()

    listed = async_to_sync(proxy.list_prompts)(connector)
    assert listed["success"] is True
    assert listed["count"] == 2
    assert [p["name"] for p in listed["prompts"]] == ["summarize", "classify"]

    rendered_sync = proxy.get_prompt_sync(connector, "summarize", {"topic": "traces"})
    rendered_async = async_to_sync(proxy.get_prompt)(
        connector, "summarize", {"topic": "traces"}
    )
    assert rendered_sync == {
        "success": True,
        "description": "Rendered summarize",
        "messages": [
            {
                "role": "user",
                "content": {"type": "text", "text": "Topic: traces"},
            }
        ],
    }
    assert rendered_async == rendered_sync


def test_validation_and_error_redaction_for_resources_and_prompts(mock_mcp_server):
    proxy = MCPConnectorProxy()
    connector = _connector()

    assert proxy.read_resource_sync(connector, "")["success"] is False
    assert proxy.get_prompt_sync(connector, "", {})["success"] is False
    assert (
        proxy.get_prompt_sync(connector, "summarize", "not-a-dict")["success"] is False
    )
    assert mock_mcp_server.requests == []

    mock_mcp_server.rpc_error = {"code": -32603, "message": "secret-internal-trace"}
    rpc_fail = proxy.read_resource_sync(connector, "file:///a.txt")
    assert rpc_fail == {"success": False, "error": "MCP request failed"}

    mock_mcp_server.rpc_error = None
    mock_mcp_server.non_connector_body = {"hello": "world"}
    non_mcp = async_to_sync(proxy.get_prompt)(connector, "summarize")
    assert non_mcp == {"success": False, "error": NOT_A_CONNECTOR}
