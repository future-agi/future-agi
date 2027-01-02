"""Discovery keeps the usable tools and accounts for every advertised tool."""

import pytest
from asgiref.sync import async_to_sync

from ee.falcon_ai.mcp_proxy import MCPConnectorProxy
from ee.falcon_ai.tests import test_mcp_tool_pages as pages

paged_server = pages.paged_server


def oversized(size=17_700):
    return {"name": "orders_export", "inputSchema": {"description": "x" * size}}


@pytest.mark.django_db
@pytest.mark.parametrize("size", [17_700, 600_000])
@pytest.mark.parametrize("action", ["authenticate", "discover"])
def test_mixed_catalog(auth_client, user, workspace, paged_server, action, size):
    connector = pages._saved_connector(user, workspace)
    paged_server.pages[None] = ([pages.LOOKUP, oversized(size)], "p2")
    url = f"{pages.LIST_URL}{connector.id}/{action}/"
    response = auth_client.post(url, {}, format="json")
    assert response.status_code == 200
    assert response.data["status"] is True
    detail = response.data["result"]
    assert detail["discovered_tools"] == [pages.LOOKUP, pages.SEARCH]
    assert detail["enabled_tool_names"] == ["lookup", "search"]
    assert detail["is_verified"] is True
    warning = detail["discovery_warning"]
    assert "orders_export" in warning and "16,384 bytes" in warning
    assert len(warning) < 200
    if action == "authenticate":
        assert warning in response.data["message"]
    saved = auth_client.get(f"{pages.LIST_URL}{connector.id}/").data["result"]
    assert saved["discovery_warning"] == warning

    paged_server.pages[None] = ([pages.LOOKUP], None)
    assert (
        not pages._discover(auth_client, connector)
        .data["result"]
        .get("discovery_warning")
    )


@pytest.mark.django_db
@pytest.mark.parametrize("tools", [[oversized()], []])
def test_no_loaded_tools_is_not_success(
    auth_client, user, workspace, paged_server, tools
):
    connector = pages._saved_connector(user, workspace)
    paged_server.pages[None] = (tools, None)
    response = auth_client.post(
        f"{pages.LIST_URL}{connector.id}/authenticate/", {}, format="json"
    )
    assert response.data["status"] is False
    assert "Connected successfully" not in response.data["message"]
    row = pages._row(connector)
    assert not row.is_verified and not row.discovered_tools
    if tools:
        assert "orders_export" in row.last_error
        assert "orders_export" in response.data["message"]


def test_async_mixed_catalog(paged_server, monkeypatch):
    proxy, saved = pages._recording_proxy(monkeypatch)
    paged_server.pages[None] = ([oversized(600_000)], "p2")
    result = async_to_sync(proxy.discover_tools)(pages._unsaved_connector())
    assert result["success"] is True
    assert result["tools"] == [pages.SEARCH]
    assert "orders_export" in result["discovery_warning"]
    assert saved == [[pages.SEARCH]]


def test_skipped_tools_still_count_toward_limit(paged_server, monkeypatch):
    proxy, saved = pages._recording_proxy(monkeypatch)
    monkeypatch.setattr(MCPConnectorProxy, "MAX_PAGED_ITEMS", 1)
    paged_server.pages[None] = ([oversized()], "p2")
    result = async_to_sync(proxy.discover_tools)(pages._unsaved_connector())
    assert result["success"] is False
    assert saved == []


@pytest.mark.django_db
def test_many_skipped_definitions_have_a_bounded_warning(
    auth_client, user, workspace, paged_server
):
    connector = pages._saved_connector(user, workspace)
    tools = [{**oversized(), "name": f"{i:0128}"} for i in range(30)]
    paged_server.pages[None] = ([pages.LOOKUP, *tools], None)
    response = pages._discover(auth_client, connector)
    assert response.status_code == 200
    warning = pages._row(connector).last_error
    assert len(warning) <= 500
    assert tools[0]["name"] in warning and "27 more" in warning
    assert response.data["result"]["discovery_warning"] == warning
