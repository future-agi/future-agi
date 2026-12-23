"""One switch opens the Call log's page and its API together."""

import pytest

from agentcc.tests import mcp_oauth_helpers as h
from tfc.constants.levels import Level
from tfc.tests.sign_in import sign_in

pytestmark = pytest.mark.django_db

EXPLORER = "AGENTCC_MCP_TOOL_CALL_EXPLORER_ENABLED"
DOWNLOAD = "AGENTCC_MCP_TOOL_CALL_DOWNLOAD_ENABLED"
STATUS = "/agentcc/gateways/default/mcp-status/"
CALLS = "/agentcc/mcp/tool-calls/"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv(EXPLORER, raising=False)
    monkeypatch.delenv(DOWNLOAD, raising=False)
    org = h.new_org("Call log switch")
    admin, _ = h.member(org, name="Admin", level=Level.ADMIN)
    return sign_in(admin, organization=org)


def _page(client):
    """What the console is told: is the page open, and can it export."""
    response = client.get(STATUS)
    assert response.status_code == 200, response.content
    features = response.json()["result"]["features"]
    return features["tool_call_explorer"], features["tool_call_download"]


def _api(client):
    """The answers of the list and of an export with no matching call."""
    calls, export = client.get(CALLS), client.get(f"{CALLS}export/")
    return (
        calls.status_code,
        calls.json().get("code"),
        export.status_code,
        export.json().get("code"),
    )


def test_the_log_is_open_when_no_switch_is_set(client):
    assert _page(client) == (True, True)
    assert _api(client) == (200, None, 400, "export_empty")


@pytest.mark.parametrize("value", ["false", "0", "off", " No "])
def test_the_switch_closes_the_page_and_the_api(client, monkeypatch, value):
    monkeypatch.setenv(EXPLORER, value)

    assert _page(client) == (False, False)
    assert _api(client) == (
        404,
        "mcp_tool_calls_disabled",
        404,
        "mcp_tool_calls_disabled",
    )


def test_the_export_has_its_own_switch(client, monkeypatch):
    monkeypatch.setenv(DOWNLOAD, "false")

    assert _page(client) == (True, False)
    assert _api(client) == (200, None, 404, "mcp_tool_call_downloads_disabled")


def test_a_missing_call_and_a_closed_log_have_different_codes(client, monkeypatch):
    one_call = f"{CALLS}00000000-0000-0000-0000-000000000000/"
    missing = client.get(one_call)
    monkeypatch.setenv(EXPLORER, "false")
    closed = client.get(one_call)

    assert (missing.status_code, closed.status_code) == (404, 404)
    assert missing.json().get("code") != "mcp_tool_calls_disabled"
    assert closed.json()["code"] == "mcp_tool_calls_disabled"
