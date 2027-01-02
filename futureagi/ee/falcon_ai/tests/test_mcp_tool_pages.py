"""Discover Tools reads every page of an MCP server's tool catalog.

Each ``nextCursor`` is sent back as ``cursor`` until the server gives none;
the tools are saved and counted only once every page has arrived. A failed
later page saves nothing, so the previous inventory and selection remain.

The server is synthetic: a mock transport answering in place of the network.
"""

import json
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from asgiref.sync import async_to_sync
from django.utils import timezone

from ee.falcon_ai import outbound
from ee.falcon_ai.mcp_proxy import MCPConnectorProxy
from ee.falcon_ai.models import MCPConnector

LIST_URL = "/falcon-ai/mcp-connectors/"
SERVER_URL = "https://mcp.example.com/mcp"
LOOKUP = {"name": "lookup", "description": "Synthetic lookup tool"}
SEARCH = {"name": "search", "description": "Synthetic search tool"}


@pytest.fixture
def paged_server(monkeypatch):
    """Page one holds ``lookup`` and ``nextCursor: "p2"``; page two holds
    ``search``. A cursor in ``failing`` is answered with HTTP 500."""
    state = SimpleNamespace(
        pages={None: ([LOOKUP], "p2"), "p2": ([SEARCH], None)},
        failing=set(),
        bodies=[],
    )

    def handler(request):
        body = json.loads(request.content or b"{}")
        state.bodies.append(body)
        cursor = (body.get("params") or {}).get("cursor")
        if cursor in state.failing:
            return httpx.Response(500)
        tools, next_cursor = state.pages[cursor]
        result = {"tools": tools}
        if next_cursor:
            result["nextCursor"] = next_cursor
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


def _saved_connector(user, workspace, **fields):
    return MCPConnector.objects.create(
        organization=workspace.organization,
        workspace=workspace,
        name="Synthetic connector",
        server_url=SERVER_URL,
        transport="streamable_http",
        auth_type="none",
        created_by=user,
        **fields,
    )


def _row(connector):
    return MCPConnector.no_workspace_objects.get(pk=connector.pk)


def _discover(auth_client, connector):
    return auth_client.post(f"{LIST_URL}{connector.id}/discover/", {}, format="json")


def _select(auth_client, connector, names):
    return auth_client.patch(
        f"{LIST_URL}{connector.id}/tools/",
        {"enabled_tool_names": names},
        format="json",
    )


@pytest.mark.django_db
class TestPagedDiscovery:
    def test_discovery_follows_next_cursor_and_saves_every_page(
        self, auth_client, user, workspace, paged_server
    ):
        connector = _saved_connector(user, workspace)

        resp = _discover(auth_client, connector)

        assert resp.status_code == 200, resp.content
        assert resp.json()["discovered_count"] == 2
        lists = [b for b in paged_server.bodies if b.get("method") == "tools/list"]
        assert [b["params"] for b in lists] == [{}, {"cursor": "p2"}]
        assert lists[0]["id"] != lists[1]["id"]
        row = _row(connector)
        assert row.discovered_tools == [LOOKUP, SEARCH]
        assert sorted(row.enabled_tool_names) == ["lookup", "search"]

    def test_a_tool_from_either_page_can_be_selected(
        self, auth_client, user, workspace, paged_server
    ):
        connector = _saved_connector(user, workspace)
        assert _discover(auth_client, connector).status_code == 200

        for name in ("search", "lookup"):
            resp = _select(auth_client, connector, [name])
            assert resp.status_code == 200, resp.content
            assert _row(connector).enabled_tool_names == [name]

    def test_a_failed_second_page_keeps_the_previous_inventory(
        self, auth_client, user, workspace, paged_server
    ):
        paged_server.failing = {"p2"}
        connector = _saved_connector(
            user,
            workspace,
            is_verified=True,
            discovered_tools=[LOOKUP, SEARCH],
            enabled_tool_names=["search"],
            last_discovery_at=timezone.now() - timedelta(days=1),
        )
        before = _row(connector).last_discovery_at

        resp = _discover(auth_client, connector)

        assert resp.status_code == 502, resp.content
        row = _row(connector)
        assert row.discovered_tools == [LOOKUP, SEARCH]
        assert row.enabled_tool_names == ["search"]
        assert row.last_discovery_at == before
        assert (
            row.last_error
            == "The connector server returned an error (HTTP 500). Try again later."
        )


def _unsaved_connector():
    return SimpleNamespace(
        id=None,
        name="Synthetic connector",
        server_url=SERVER_URL,
        transport="streamable_http",
        auth_type="none",
    )


def _recording_proxy(monkeypatch):
    # The saves are recorded instead of written; no database is used.
    monkeypatch.setattr(
        "channels.db.close_old_connections", lambda: None, raising=False
    )
    proxy = MCPConnectorProxy()
    saved = []
    monkeypatch.setattr(
        proxy, "_save_discovery", lambda c, tools, warning: saved.append(tools) or True
    )
    monkeypatch.setattr(proxy, "_save_error", lambda *args: True)
    return proxy, saved


@pytest.mark.parametrize(
    ("status", "auth_type", "message"),
    [
        (401, "none", "Sign in to use this connector."),
        (
            401,
            "bearer",
            "The connector rejected the API key or bearer token. Check it and try again.",
        ),
        (
            401,
            "api_key",
            "The connector rejected the API key. Check the key and try again.",
        ),
        (
            403,
            "bearer",
            "The connector denied access. Check your credentials and permissions.",
        ),
        (
            503,
            "none",
            "The connector server returned an error (HTTP 503). Try again later.",
        ),
        (None, "none", "The MCP server did not answer in time."),
    ],
)
def test_connection_failure_explains_next_step(status, auth_type, message, monkeypatch):
    proxy, _ = _recording_proxy(monkeypatch)
    connector = _unsaved_connector()
    connector.auth_type = auth_type
    monkeypatch.setattr(proxy, "_build_headers", lambda c: {})

    def fail(*args, **kwargs):
        if status is None:
            raise httpx.ReadTimeout("private response")
        response = httpx.Response(status, request=httpx.Request("POST", SERVER_URL))
        response.raise_for_status()

    monkeypatch.setattr(proxy, "_post_jsonrpc", fail)
    assert proxy.test_connection_sync(connector) == {"success": False, "error": message}
    assert proxy.discover_tools_sync(connector) == {"success": False, "error": message}


class TestAsyncPagedDiscovery:
    def test_async_discovery_saves_every_page(self, paged_server, monkeypatch):
        proxy, saved = _recording_proxy(monkeypatch)

        result = async_to_sync(proxy.discover_tools)(_unsaved_connector())

        assert result == {"success": True, "tools": [LOOKUP, SEARCH], "count": 2}
        assert saved == [[LOOKUP, SEARCH]]

    def test_a_repeated_cursor_fails_without_saving(self, paged_server, monkeypatch):
        paged_server.pages["p2"] = ([SEARCH], "p2")
        proxy, saved = _recording_proxy(monkeypatch)

        result = async_to_sync(proxy.discover_tools)(_unsaved_connector())

        assert result == {
            "success": False,
            "error": "MCP request failed",
        }
        assert saved == []


class TestPagedDiscoveryBounds:
    def test_paged_discovery_enforces_item_count_cap(self, paged_server, monkeypatch):
        proxy, saved = _recording_proxy(monkeypatch)
        monkeypatch.setattr(proxy, "MAX_PAGED_ITEMS", 1)

        result = async_to_sync(proxy.discover_tools)(_unsaved_connector())

        assert result["success"] is False
        assert saved == []

    def test_paged_discovery_enforces_overall_deadline(self, paged_server, monkeypatch):
        import ee.falcon_ai.mcp_proxy as mcp_proxy_mod

        proxy, saved = _recording_proxy(monkeypatch)
        monkeypatch.setattr(proxy, "PAGED_DISCOVERY_DEADLINE", 5.0)
        ticks = iter([100.0, 100.5, 106.0])
        monkeypatch.setattr(
            mcp_proxy_mod,
            "time",
            SimpleNamespace(monotonic=lambda: next(ticks, 106.0)),
        )

        result = async_to_sync(proxy.discover_tools)(_unsaved_connector())

        assert result["success"] is False
        assert saved == []
        lists = [b for b in paged_server.bodies if b.get("method") == "tools/list"]
        assert len(lists) == 1

    def test_paged_discovery_enforces_aggregate_byte_cap(
        self, paged_server, monkeypatch
    ):
        proxy, saved = _recording_proxy(monkeypatch)
        # Each definition fits on its own, but together they cross 256 KiB.
        tools = [{"name": f"tool_{i}", "description": "x" * 10_000} for i in range(28)]
        paged_server.pages[None] = (tools[:14], "p2")
        paged_server.pages["p2"] = (tools[14:], None)

        result = async_to_sync(proxy.discover_tools)(_unsaved_connector())

        assert result["success"] is False
        assert saved == []
