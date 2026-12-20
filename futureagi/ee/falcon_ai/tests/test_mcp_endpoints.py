import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from asgiref.sync import async_to_sync

from ee.falcon_ai import mcp_proxy, outbound
from ee.falcon_ai.mcp_proxy import MCPConnectorProxy

ORIGIN = "https://mcp.example.test"
QUERY = "?tag=a%2Fb&tag=c&api_key=dummy/"


@pytest.mark.parametrize(
    "transport,path,fragment,expected_paths",
    [
        ("sse", "/sse", "", ["/mcp", "/sse"]),
        ("sse", "/v1/sse/", "#ignored", ["/v1/mcp", "/v1/sse/"]),
        ("sse", "/v1", "#ignored", ["/v1/mcp", "/v1"]),
        ("streamable_http", "/v1", "", ["/v1", "/v1/mcp"]),
        ("streamable_http", "/mcp", "#ignored", ["/mcp"]),
    ],
)
def test_candidate_order_and_query(transport, path, fragment, expected_paths):
    connector = SimpleNamespace(
        transport=transport, server_url=ORIGIN + path + QUERY + fragment
    )

    assert MCPConnectorProxy()._get_endpoint_urls(connector) == [
        ORIGIN + path + QUERY for path in expected_paths
    ]


@pytest.mark.parametrize(
    "transport,server_url,expected",
    [
        ("streamable_http", f"{ORIGIN}/mcp/?", [f"{ORIGIN}/mcp/"]),
        ("streamable_http", f"{ORIGIN}/mcp/", [f"{ORIGIN}/mcp"]),
        ("sse", f"{ORIGIN}/sse/?", [f"{ORIGIN}/mcp", f"{ORIGIN}/sse/"]),
    ],
)
def test_empty_query_keeps_the_configured_path(transport, server_url, expected):
    connector = SimpleNamespace(transport=transport, server_url=server_url)
    assert MCPConnectorProxy()._get_endpoint_urls(connector) == expected


def test_discover_tools_at_keyed_mcp_endpoint(monkeypatch):
    tools = [{"name": "lookup", "inputSchema": {"type": "object"}}]

    def handle(request):
        assert request.method == "POST"
        if request.url.path == "/sse":
            return httpx.Response(405)
        assert request.url.path == "/mcp"
        if request.url.params.get("api_key") != "dummy":
            return httpx.Response(401)
        rpc = json.loads(request.content)
        assert rpc["method"] == "tools/list"
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": rpc["id"], "result": {"tools": tools}}
        )

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(
        outbound, "client", lambda timeout: httpx.Client(transport=transport)
    )
    log = Mock()
    monkeypatch.setattr(mcp_proxy, "logger", log)
    saved = Mock(
        side_effect=lambda conn, updates, **_kw: [
            setattr(conn, k, v) for k, v in updates.items()
        ]
    )
    monkeypatch.setattr(mcp_proxy, "save_connector", saved)
    connector = SimpleNamespace(
        server_url=ORIGIN + "/sse?api_key=dummy",
        transport="sse",
        name="Docs",
        auth_type="none",
        discovered_tools=[],
    )

    result = MCPConnectorProxy().discover_tools_sync(connector)

    assert result == {"success": True, "count": 1, "tools": tools}
    assert connector.discovered_tools == tools
    saved.assert_called_once()
    assert saved.call_args.args[0] is connector
    assert saved.call_args.args[1]["discovered_tools"] == tools
    log.debug.assert_called_once_with(
        "mcp_endpoint_success", url=ORIGIN + "/mcp", connector="Docs"
    )


@pytest.mark.parametrize("use_async", [False, True])
def test_failed_attempts_keep_query_out_of_logs_and_error(monkeypatch, use_async):
    transport = httpx.MockTransport(
        lambda req: httpx.Response(401 if req.url.path == "/mcp" else 405)
    )
    monkeypatch.setattr(
        outbound, "client", lambda timeout: httpx.Client(transport=transport)
    )
    monkeypatch.setattr(
        outbound, "async_client", lambda timeout: httpx.AsyncClient(transport=transport)
    )
    log = Mock()
    monkeypatch.setattr(mcp_proxy, "logger", log)
    connector = SimpleNamespace(
        server_url=ORIGIN + "/sse" + QUERY, transport="sse", name="Docs"
    )
    proxy = MCPConnectorProxy()
    post = (
        async_to_sync(proxy._async_post_with_fallback)
        if use_async
        else proxy._post_with_fallback
    )

    with pytest.raises(httpx.HTTPStatusError) as caught:
        post(connector, {"method": "tools/list"}, {})

    assert caught.value.response.status_code == 405
    assert [args[0] for args, _ in log.debug.call_args_list] == [
        "mcp_endpoint_attempt_failed",
        "mcp_init_then_request_failed",
    ]
    assert all("url" not in fields for _, fields in log.debug.call_args_list)
    for marker in ("api_key", "dummy"):
        assert marker not in str(log.mock_calls)
        assert marker not in str(caught.value)


def test_cached_endpoint_timeout_keeps_retry_category_not_url(monkeypatch):
    def timeout(request):
        raise httpx.ReadTimeout(f"Timed out calling {request.url}", request=request)

    transport = httpx.MockTransport(timeout)
    monkeypatch.setattr(
        outbound, "client", lambda timeout: httpx.Client(transport=transport)
    )
    proxy = MCPConnectorProxy()
    url = ORIGIN + "/mcp" + QUERY
    monkeypatch.setattr(proxy, "_get_cached_session", lambda connector: ("sid", url))

    with pytest.raises(httpx.TimeoutException) as caught:
        proxy._post_with_fallback(SimpleNamespace(), {"method": "tools/list"}, {})

    assert "api_key" not in str(caught.value)
    assert "dummy" not in str(caught.value)
