"""The OAuth callback page carries its result as data and refreshes only the
connector the flow belongs to."""

import json
import uuid
from html.parser import HTMLParser

import pytest

from ee.falcon_ai.mcp_proxy import MCPConnectorProxy
from ee.falcon_ai.models import MCPConnector

UI_ORIGIN = "https://app.example.com"
TOOLS = [
    {"name": "lookup", "description": "Look a record up."},
    {"name": "create_ticket", "description": "Open a ticket."},
]


def _callback_url(connector_id):
    return f"/falcon-ai/mcp-connectors/{connector_id}/oauth/callback/"


class _CallbackPage(HTMLParser):
    """Collects paragraphs and scripts without running anything."""

    def __init__(self):
        super().__init__()
        self.paragraphs = []
        self.scripts = []
        self._open = []

    def handle_starttag(self, tag, attrs):
        if self._open and self._open[-1][0] == "p":
            self._open[-1][1]["children"].append(tag)
        if tag == "p":
            entry = {"text": "", "children": []}
            self.paragraphs.append(entry)
            self._open.append((tag, entry))
        elif tag == "script":
            entry = {"attrs": dict(attrs), "text": ""}
            self.scripts.append(entry)
            self._open.append((tag, entry))

    def handle_endtag(self, tag):
        if self._open and self._open[-1][0] == tag:
            self._open.pop()

    def handle_data(self, data):
        if self._open:
            self._open[-1][1]["text"] += data


def _parse(resp):
    page = _CallbackPage()
    page.feed(resp.content.decode())
    page.close()
    return page


def _result(page):
    blocks = [s for s in page.scripts if s["attrs"].get("id") == "oauth-result"]
    assert len(blocks) == 1
    assert blocks[0]["attrs"].get("type") == "application/json"
    return json.loads(blocks[0]["text"])


def _executable_scripts(page):
    return [s for s in page.scripts if s["attrs"].get("type") != "application/json"]


@pytest.fixture
def ui_origin(settings):
    settings.FRONTEND_BASE_URL = UI_ORIGIN
    return UI_ORIGIN


@pytest.mark.django_db
class TestCallbackErrorPage:
    def test_description_is_shown_as_text(self, api_client, ui_origin):
        connector_id = uuid.uuid4()

        resp = api_client.get(
            _callback_url(connector_id),
            {"error": "access_denied", "error_description": "<em>Denied</em>"},
        )

        assert resp.status_code == 400
        page = _parse(resp)

        assert len(page.paragraphs) == 1
        assert page.paragraphs[0]["text"] == "<em>Denied</em>"
        assert page.paragraphs[0]["children"] == []

        scripts = _executable_scripts(page)
        assert scripts
        for script in scripts:
            assert "Denied" not in script["text"]

        result = _result(page)
        assert result["message"] == {
            "type": "falcon_oauth_callback",
            "status": "error",
            "message": "<em>Denied</em>",
            "connector_id": str(connector_id),
        }
        assert result["target_origin"] == ui_origin

    def test_data_block_cannot_close_its_element(self, api_client, ui_origin):
        resp = api_client.get(
            _callback_url(uuid.uuid4()),
            {
                "error": "access_denied",
                "error_description": "</script><p>Extra</p>",
            },
        )

        page = _parse(resp)

        assert len(page.paragraphs) == 1
        assert page.paragraphs[0]["text"] == "</script><p>Extra</p>"
        assert _result(page)["message"]["message"] == "</script><p>Extra</p>"

    def test_result_is_posted_to_the_ui_origin_only(self, api_client, settings):
        settings.FRONTEND_BASE_URL = f"{UI_ORIGIN}/app"

        resp = api_client.get(_callback_url(uuid.uuid4()), {"error": "access_denied"})

        page = _parse(resp)
        assert _result(page)["target_origin"] == UI_ORIGIN
        assert "'*'" not in resp.content.decode()


@pytest.mark.django_db
class TestCallbackRefreshesOneConnector:
    @pytest.fixture
    def connectors(self, user, workspace):
        def make(name, **fields):
            return MCPConnector.objects.create(
                organization=user.organization,
                workspace=workspace,
                name=name,
                server_url="https://mcp.example.com/mcp",
                auth_type="oauth",
                created_by=user,
                **fields,
            )

        first = make("First", oauth_state="state-first")
        second = make(
            "Second",
            oauth_state="state-second",
            discovered_tools=TOOLS,
            enabled_tool_names=["lookup"],
            is_verified=True,
        )
        return first, second

    @pytest.fixture
    def discovered(self, monkeypatch):
        calls = []

        def exchange(connector, code, redirect_uri):
            return {}

        def discover(proxy, connector):
            calls.append(connector.id)
            proxy._save_discovery(connector, TOOLS)
            return {"success": True, "count": len(TOOLS), "tools": TOOLS}

        monkeypatch.setattr(
            "ee.falcon_ai.oauth_client.exchange_code_for_tokens", exchange
        )
        monkeypatch.setattr(MCPConnectorProxy, "discover_tools_sync", discover)
        return calls

    def test_success_discovers_only_the_flow_connector(
        self, api_client, ui_origin, connectors, discovered
    ):
        first, second = connectors

        resp = api_client.get(
            _callback_url(first.id), {"code": "code", "state": "state-first"}
        )

        assert resp.status_code == 200
        assert discovered == [first.id]

        second.refresh_from_db()
        assert second.enabled_tool_names == ["lookup"]

        result = _result(_parse(resp))
        assert result["message"]["status"] == "success"
        assert result["message"]["connector_id"] == str(first.id)

    def test_state_of_another_connector_is_refused(
        self, api_client, ui_origin, connectors, discovered
    ):
        first, second = connectors

        resp = api_client.get(
            _callback_url(first.id), {"code": "code", "state": "state-second"}
        )

        assert resp.status_code == 400
        assert discovered == []

        second.refresh_from_db()
        assert second.enabled_tool_names == ["lookup"]
