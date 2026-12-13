"""Each MCP connector keeps its own remote session, even when several
connectors point at the same server URL."""

import json
import re
import threading
import uuid
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from asgiref.sync import async_to_sync
from channels.db import database_sync_to_async
from django.db import connections
from django.utils import timezone

from accounts.models import Workspace
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from ai_tools.base import ToolContext
from conftest import WorkspaceAwareAPIClient
from ee.falcon_ai import mcp_proxy, outbound
from ee.falcon_ai.agent import AgentLoop
from ee.falcon_ai.mcp_proxy import MCPConnectorProxy
from ee.falcon_ai.mcp_tools import MCPToolWrapper, load_mcp_tools
from ee.falcon_ai.models import MCPConnector
from ee.falcon_ai.oauth_client import _decode_token, _encode_token
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    restored_workspace_context,
    set_workspace_context,
)

LIST_URL = "/falcon-ai/mcp-connectors/"
SERVER_URL = "https://mcp.example.com/mcp"
SSE_SERVER_URL = "https://mcp.example.com/sse"
MARKER = "marker-kept-in-first-session"
NOTHING_STORED = "nothing stored in this session"
NO_LONGER_AVAILABLE = "Tool 'remember' is no longer available"
TOKEN_URL = "https://auth.example.com/token"
STORED_ACCESS = "synthetic-stored-access"
STORED_REFRESH = "synthetic-stored-refresh"
REFRESHED_ACCESS = "synthetic-refreshed-access"
REFRESHED_REFRESH = "synthetic-refreshed-refresh"
# Function names OpenAI and Anthropic accept in tool declarations.
PROVIDER_TOOL_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")

TOOLS = [
    {
        "name": "remember",
        "description": "Keep a value in this session",
        "inputSchema": {
            "type": "object",
            "properties": {"value": {"type": "string"}},
            "required": ["value"],
        },
    },
    {
        "name": "recall",
        "description": "Read the value kept in this session",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


class StatefulMCPServer:
    """In-memory MCP server that keeps one value per session.

    Requests without a session are answered with 400 so the client runs the
    initialize handshake. Requests for a session the server does not know
    (or every session, while ``reject_sessions`` is set) are answered with
    404. ``recall`` returns a tool error when the session holds no value.
    """

    def __init__(self):
        self.sessions = {}
        self.issued = []
        self.calls = []
        self.request_urls = []
        self.reject_sessions = False

    def handle(self, request):
        body = json.loads(request.content or b"{}")
        method = body.get("method")
        session_id = request.headers.get("mcp-session-id")
        tool = (body.get("params") or {}).get("name")
        self.calls.append((session_id, method, tool))
        self.request_urls.append(str(request.url))

        if method == "initialize":
            session_id = f"session-{len(self.issued) + 1}"
            self.issued.append(session_id)
            self.sessions[session_id] = {}
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": body.get("id"), "result": {}},
                headers={"mcp-session-id": session_id},
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        if session_id is None:
            return httpx.Response(400)
        if self.reject_sessions or session_id not in self.sessions:
            return httpx.Response(404)

        store = self.sessions[session_id]
        if method == "tools/list":
            return self._reply(body, {"tools": TOOLS})
        if method == "tools/call" and tool == "remember":
            store["value"] = body["params"]["arguments"]["value"]
            return self._reply(body, self._text("stored"))
        if method == "tools/call" and tool == "recall":
            if "value" not in store:
                return self._reply(body, self._text(NOTHING_STORED, is_error=True))
            return self._reply(body, self._text(store["value"]))
        return httpx.Response(400)

    @staticmethod
    def _text(text, is_error=False):
        return {"content": [{"type": "text", "text": text}], "isError": is_error}

    @staticmethod
    def _reply(body, result):
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": body.get("id"), "result": result}
        )


@pytest.fixture
def mcp_server(monkeypatch):
    """One process-level session cache (one worker) and a mock MCP server."""
    server = StatefulMCPServer()
    transport = httpx.MockTransport(server.handle)
    monkeypatch.setattr(MCPConnectorProxy, "_session_cache", {})
    monkeypatch.setattr(
        outbound, "client", lambda timeout: httpx.Client(transport=transport)
    )
    monkeypatch.setattr(
        outbound,
        "async_client",
        lambda timeout: httpx.AsyncClient(transport=transport),
    )
    return server


def _chat(user, workspace, tool_name, **args):
    """Run a connector tool the way a Falcon chat does for this workspace."""
    return _run_tool(user, workspace, f"mcp_notes_{tool_name}", **args)


def _run_tool(user, workspace, declared_name, **args):
    """Run the connector tool the model called by its declared name."""
    organization = user.organization
    set_workspace_context(workspace=workspace, organization=organization, user=user)
    try:
        tools = load_mcp_tools(organization, workspace)
        tool = next(t for t in tools if t.name == declared_name)
        params = tool.input_model.model_validate(args)
        context = ToolContext(user=user, organization=organization, workspace=workspace)
        return async_to_sync(tool.async_execute)(params, context)
    finally:
        clear_workspace_context()


def _declared_names(user, workspace, tools=None):
    """Tool names in the function declarations Falcon sends to the model."""
    organization = user.organization
    set_workspace_context(workspace=workspace, organization=organization, user=user)
    try:
        if tools is None:
            tools = load_mcp_tools(organization, workspace)
        context = ToolContext(user=user, organization=organization, workspace=workspace)
        # Declarations do not read the conversation.
        agent = AgentLoop(context, None)
        agent.tools = list(tools)
        return [t["function"]["name"] for t in agent._tools_as_openai_format()]
    finally:
        clear_workspace_context()


def _wrapper(connector_name, tool_name):
    connector = SimpleNamespace(id=uuid.uuid4(), name=connector_name)
    return MCPToolWrapper(connector, {"name": tool_name})


class TestModelToolNames:
    def test_accepted_names_keep_their_form(self):
        assert _wrapper("Notes", "remember").name == "mcp_notes_remember"
        assert _wrapper("my-Notes", "get item").name == "mcp_my_notes_get_item"

    def test_alias_is_stable_and_keeps_the_remote_name(self):
        first = _wrapper("Linear (prod)", "create_issue")
        again = _wrapper("Linear (prod)", "create_issue")

        assert PROVIDER_TOOL_NAME.fullmatch(first.name)
        assert first.name == again.name
        assert first.name.startswith("mcp_linear__prod__create_issue_")
        assert first._remote_tool_name == "create_issue"

    def test_names_alike_after_cleanup_get_distinct_aliases(self):
        long_tool = "getAccessibleAtlassianResources"
        pairs = [
            ("Linear (prod)", "create_issue"),
            ("Linear [prod]", "create_issue"),
            ("Linear _prod_", "create_issue"),
            ("atlassian-confluence-production", long_tool),
            ("atlassian-confluence-production", f"{long_tool}ById"),
        ]

        names = {_wrapper(connector, tool).name for connector, tool in pairs}

        assert len(names) == len(pairs)
        assert all(PROVIDER_TOOL_NAME.fullmatch(name) for name in names)


@pytest.mark.django_db(transaction=True)
class TestDeclaredConnectorToolNames:
    def test_declarations_use_names_providers_accept(self, user, workspace):
        tools = [
            _wrapper("Linear (prod)", "create_issue"),
            _wrapper("[acme.io](http://acme.io)", "search"),
            _wrapper(
                "atlassian-confluence-production", "getAccessibleAtlassianResources"
            ),
        ]

        names = _declared_names(user, workspace, tools)

        assert len(names) == len(tools)
        assert all(PROVIDER_TOOL_NAME.fullmatch(name) for name in names), names

    def test_renamed_tool_calls_the_remote_tool_name(
        self, auth_client, user, workspace, mcp_server
    ):
        connector = MCPConnector.no_workspace_objects.create(
            organization=user.organization,
            workspace=workspace,
            name="Notes (prod)",
            server_url=SERVER_URL,
            created_by=user,
        )
        url = f"{LIST_URL}{connector.id}/discover/"
        assert auth_client.post(url, {}, format="json").status_code == 200

        names = _declared_names(user, workspace)
        assert len(names) == len(TOOLS)
        assert all(PROVIDER_TOOL_NAME.fullmatch(name) for name in names), names
        remember = next(name for name in names if "remember" in name)

        result = _run_tool(user, workspace, remember, value=MARKER)

        assert not result.is_error
        calls = [c[2] for c in mcp_server.calls if c[1] == "tools/call"]
        assert calls == ["remember"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize(
    "change",
    [
        {"enabled_tool_names": ["recall"]},
        {"discovered_tools": [TOOLS[1]]},
        {"is_active": False},
        {"is_verified": False},
    ],
    ids=["deselected", "not-discovered", "inactive", "unverified"],
)
def test_loaded_tool_checks_current_settings(
    user, workspace, mcp_server, use_async, change
):
    org = user.organization
    with restored_workspace_context(workspace=workspace, organization=org, user=user):
        connector = MCPConnector.objects.create(
            organization=org,
            workspace=workspace,
            name="Notes",
            server_url=SERVER_URL,
            created_by=user,
            is_verified=True,
            discovered_tools=TOOLS,
            enabled_tool_names=[],
        )
        tools = load_mcp_tools(org, workspace)
        tool = next(t for t in tools if t.name == "mcp_notes_remember")
        execute = async_to_sync(tool.async_execute) if use_async else tool.execute
        params = tool.input_model(value=MARKER)
        context = ToolContext(user=user, organization=org, workspace=workspace)

        assert execute(params, context).content == "stored"
        mcp_server.calls.clear()
        MCPConnector.objects.filter(pk=connector.pk).update(**change)

        result = execute(params, context)
        assert result.is_error
        assert "no longer available" in result.content
        assert mcp_server.calls == []


class ScriptedMCPServer(StatefulMCPServer):
    """Answers the next tool calls of a session with the queued statuses and
    runs ``on_call`` (on its own thread) before each of those answers."""

    def __init__(self):
        super().__init__()
        self.statuses = []
        self.on_call = None
        self.on_method = {}

    def handle(self, request):
        body = json.loads(request.content or b"{}")
        session_id = request.headers.get("mcp-session-id")
        if body.get("method") in self.on_method:
            _in_thread(self.on_method[body["method"]])
        if (
            body.get("method") == "tools/call"
            and session_id in self.sessions
            and self.statuses
        ):
            self.calls.append((session_id, "tools/call", body["params"]["name"]))
            if self.on_call:
                _in_thread(self.on_call)
            return httpx.Response(self.statuses.pop(0))
        return super().handle(request)


def _in_thread(action):
    def run():
        try:
            action()
        finally:
            connections.close_all()

    worker = threading.Thread(target=run)
    worker.start()
    worker.join()


@pytest.fixture
def scripted_server(monkeypatch):
    server = ScriptedMCPServer()
    transport = httpx.MockTransport(server.handle)
    monkeypatch.setattr(MCPConnectorProxy, "_session_cache", {})
    monkeypatch.setattr(
        outbound, "client", lambda timeout: httpx.Client(transport=transport)
    )
    monkeypatch.setattr(
        outbound,
        "async_client",
        lambda timeout: httpx.AsyncClient(transport=transport),
    )

    async def no_wait(seconds):
        return None

    monkeypatch.setattr(mcp_proxy.asyncio, "sleep", no_wait)
    monkeypatch.setattr(mcp_proxy.time, "sleep", lambda seconds: None)
    return server


def _notes_tool(user, workspace, **fields):
    org = user.organization
    connector = MCPConnector.objects.create(
        organization=org,
        workspace=workspace,
        name="Notes",
        server_url=SERVER_URL,
        created_by=user,
        is_verified=True,
        discovered_tools=TOOLS,
        enabled_tool_names=[],
        **fields,
    )
    tools = load_mcp_tools(org, workspace)
    tool = next(t for t in tools if t.name == "mcp_notes_remember")
    context = ToolContext(user=user, organization=org, workspace=workspace)
    return connector, tool, tool.input_model(value=MARKER), context


def _other_workspace(user):
    """A second synthetic workspace in the user's organization."""
    return Workspace.no_workspace_objects.create(
        name=f"Synthetic turn {uuid.uuid4().hex[:8]}",
        organization=user.organization,
        created_by=user,
        is_active=True,
        is_default=False,
    )


def _member_of(organization, workspaces):
    """Synthetic organization member whose role does not reach every
    workspace; they can use ``workspaces`` only."""
    member = User.objects.create_user(
        email=f"mcp-member-{uuid.uuid4().hex}@example.invalid",
        password="Synthetic-mcp-member-password",
        name="Synthetic MCP Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    org_membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=member,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    for workspace in workspaces:
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=member,
            workspace=workspace,
            defaults={
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "level": Level.WORKSPACE_MEMBER,
                "is_active": True,
                "organization_membership": org_membership,
            },
        )
    return User.objects.get(pk=member.pk)


def _deactivate_connector(user, workspace, connector):
    MCPConnector.no_workspace_objects.filter(pk=connector.pk).update(is_active=False)


def _disable_tool(user, workspace, connector):
    MCPConnector.no_workspace_objects.filter(pk=connector.pk).update(
        enabled_tool_names=["recall"]
    )


def _leave_organization(user, workspace, connector):
    OrganizationMembership.no_workspace_objects.filter(
        user_id=user.id, organization_id=user.organization.id
    ).update(is_active=False)


def _close_workspace(user, workspace, connector):
    Workspace.no_workspace_objects.filter(id=workspace.id).update(is_active=False)


def _deactivate_user(user, workspace, connector):
    User.objects.filter(pk=user.pk).update(is_active=False)


CHANGES = [
    _deactivate_connector,
    _disable_tool,
    _leave_organization,
    _close_workspace,
    _deactivate_user,
]
CHANGE_IDS = [
    "inactive",
    "tool-disabled",
    "left-organization",
    "workspace-closed",
    "user-inactive",
]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
class TestEveryOutboundAttemptIsChecked:
    def _execute(self, tool, use_async):
        return async_to_sync(tool.async_execute) if use_async else tool.execute

    def test_first_attempt_and_allowed_retry_are_sent(
        self, user, workspace, scripted_server, use_async
    ):
        org = user.organization
        with restored_workspace_context(
            workspace=workspace, organization=org, user=user
        ):
            _, tool, params, context = _notes_tool(user, workspace)
            execute = self._execute(tool, use_async)

            first = execute(params, context)
            assert first.content == "stored"
            scripted_server.calls.clear()
            scripted_server.statuses = [503]
            retried = execute(params, context)

        assert retried.content == "stored"
        sent = [c[1] for c in scripted_server.calls]
        assert sent == ["tools/call", "tools/call"]

    @pytest.mark.parametrize("change", CHANGES, ids=CHANGE_IDS)
    def test_retry_after_a_change_is_not_sent(
        self, user, workspace, scripted_server, use_async, change
    ):
        org = user.organization
        with restored_workspace_context(
            workspace=workspace, organization=org, user=user
        ):
            connector, tool, params, context = _notes_tool(user, workspace)
            execute = self._execute(tool, use_async)
            assert execute(params, context).content == "stored"
            scripted_server.calls.clear()
            scripted_server.statuses = [503]
            scripted_server.on_call = lambda: change(user, workspace, connector)

            result = execute(params, context)

        assert result.is_error
        assert "no longer available" in result.content
        assert [c[1] for c in scripted_server.calls] == ["tools/call"]

    @pytest.mark.parametrize(
        "step,sent",
        [
            ("initialize", ["tools/call", "initialize"]),
            (
                "notifications/initialized",
                ["tools/call", "initialize", "notifications/initialized"],
            ),
        ],
        ids=["during-initialize", "during-notification"],
    )
    @pytest.mark.parametrize(
        "change", [_disable_tool, _leave_organization], ids=["tool-disabled", "left"]
    )
    def test_new_session_requests_are_each_checked(
        self, user, workspace, scripted_server, use_async, change, step, sent
    ):
        org = user.organization
        with restored_workspace_context(
            workspace=workspace, organization=org, user=user
        ):
            connector, tool, params, context = _notes_tool(user, workspace)
            execute = self._execute(tool, use_async)
            scripted_server.on_method[step] = lambda: change(user, workspace, connector)

            result = execute(params, context)

        assert result.is_error
        assert "no longer available" in result.content
        assert [c[1] for c in scripted_server.calls] == sent

    def test_retry_after_losing_the_turn_workspace_is_not_sent(
        self, user, workspace, scripted_server, use_async
    ):
        # The connector belongs to ``workspace``; the turn runs in another
        # workspace of the same organization, and the member can use both.
        org = user.organization
        turn_workspace = _other_workspace(user)
        member = _member_of(org, [workspace, turn_workspace])
        # The connector is read through the workspace-scoped manager, so the
        # ambient workspace stays the connector's; the turn's workspace comes
        # only from the ToolContext.
        with restored_workspace_context(
            workspace=workspace, organization=org, user=member
        ):
            connector, tool, params, _ = _notes_tool(member, workspace)
            context = ToolContext(
                user=member, organization=org, workspace=turn_workspace
            )
            execute = self._execute(tool, use_async)
            assert execute(params, context).content == "stored"
            scripted_server.calls.clear()
            scripted_server.statuses = [503]
            scripted_server.on_call = lambda: _close_workspace(
                member, turn_workspace, connector
            )

            result = execute(params, context)

        assert result.is_error
        assert "no longer available" in result.content
        assert [c[1] for c in scripted_server.calls] == ["tools/call"]

    @pytest.mark.parametrize("change", CHANGES[2:4], ids=CHANGE_IDS[2:4])
    def test_fallback_after_access_loss_is_not_sent(
        self, user, workspace, scripted_server, use_async, change
    ):
        org = user.organization
        with restored_workspace_context(
            workspace=workspace, organization=org, user=user
        ):
            connector, tool, params, context = _notes_tool(user, workspace)
            execute = self._execute(tool, use_async)
            assert execute(params, context).content == "stored"
            scripted_server.calls.clear()
            scripted_server.statuses = [404]
            scripted_server.on_call = lambda: change(user, workspace, connector)

            result = execute(params, context)

        assert result.is_error
        assert "no longer available" in result.content
        assert [c[1] for c in scripted_server.calls] == ["tools/call"]
        assert scripted_server.issued == ["session-1"]


class OAuthMCPServer(StatefulMCPServer):
    """The mock MCP server with its authorization server, whose token
    endpoint answers every refresh with new tokens. Token requests and the
    Authorization header of each MCP request are recorded."""

    def __init__(self):
        super().__init__()
        self.token_requests = []
        self.authorizations = []

    def handle(self, request):
        # A token request is form-encoded, so it is told apart by its URL
        # before any body is read as JSON.
        if str(request.url) == TOKEN_URL:
            self.token_requests.append(request)
            return httpx.Response(
                200,
                json={
                    "access_token": REFRESHED_ACCESS,
                    "refresh_token": REFRESHED_REFRESH,
                    "expires_in": 3600,
                },
            )
        self.authorizations.append(request.headers.get("authorization"))
        return super().handle(request)


@pytest.fixture
def oauth_server(monkeypatch):
    """One process-level session cache, a mock MCP server and its
    authorization server."""
    server = OAuthMCPServer()
    transport = httpx.MockTransport(server.handle)
    monkeypatch.setattr(MCPConnectorProxy, "_session_cache", {})
    monkeypatch.setattr(
        outbound, "client", lambda timeout: httpx.Client(transport=transport)
    )
    monkeypatch.setattr(
        outbound,
        "async_client",
        lambda timeout: httpx.AsyncClient(transport=transport),
    )
    return server


def _due_for_refresh(expires_at=None):
    """OAuth settings of a connector whose access token is due for a refresh:
    it expired five minutes ago, unless ``expires_at`` says otherwise."""
    if expires_at is None:
        expires_at = timezone.now() - timedelta(minutes=5)
    return {
        "auth_type": "oauth",
        "oauth_server_metadata": {"token_endpoint": TOKEN_URL},
        "oauth_client_id": "synthetic-client",
        "oauth_access_token": _encode_token(STORED_ACCESS),
        "oauth_refresh_token": _encode_token(STORED_REFRESH),
        "oauth_token_expires_at": expires_at,
    }


def _stored_tokens(connector):
    """The access and refresh tokens stored for ``connector`` now."""
    row = MCPConnector.no_workspace_objects.get(pk=connector.pk)
    return (
        _decode_token(row.oauth_access_token),
        _decode_token(row.oauth_refresh_token),
    )


def _wrapper_check(tool, context, use_async):
    """The pre-send check the tool wrapper hands to the proxy."""

    async def async_check():
        await database_sync_to_async(tool._check_attempt)(context)

    def sync_check():
        tool._check_attempt(context)

    return async_check if use_async else sync_check


def _counting_check(tool, context, use_async, checks):
    """The wrapper's pre-send check, recording each run in ``checks``."""
    check = _wrapper_check(tool, context, use_async)

    async def async_counted():
        checks.append("check")
        await check()

    def sync_counted():
        checks.append("check")
        check()

    return async_counted if use_async else sync_counted


def _proxy_call(tool, connector, context, use_async, before_send=None):
    """Call the proxy directly, as the wrapper does once its entry check has
    passed, with ``before_send`` or else the wrapper's own pre-send check."""
    if before_send is None:
        before_send = _wrapper_check(tool, context, use_async)
    proxy = MCPConnectorProxy()
    args = (connector, "remember", {"value": MARKER})
    if use_async:
        return async_to_sync(proxy.execute_tool)(*args, before_send=before_send)
    return proxy.execute_tool_sync(*args, before_send=before_send)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
class TestTokenRefreshIsChecked:
    """Refreshing an OAuth token is a request to the provider's token
    endpoint, so it is checked like every request to the MCP server: a
    connector the check refuses does not refresh its token either."""

    def _execute(self, tool, use_async):
        return async_to_sync(tool.async_execute) if use_async else tool.execute

    @pytest.mark.parametrize("change", CHANGES, ids=CHANGE_IDS)
    def test_a_refused_connector_does_not_refresh(
        self, user, workspace, oauth_server, use_async, change
    ):
        org = user.organization
        with restored_workspace_context(
            workspace=workspace, organization=org, user=user
        ):
            connector, tool, _, context = _notes_tool(
                user, workspace, **_due_for_refresh()
            )
            change(user, workspace, connector)

            result = _proxy_call(tool, connector, context, use_async)

        # The same answer as a refused request to the MCP server.
        assert result == {"content": NO_LONGER_AVAILABLE, "is_error": True}
        assert oauth_server.token_requests == []
        assert oauth_server.calls == []
        assert _stored_tokens(connector) == (STORED_ACCESS, STORED_REFRESH)

    @pytest.mark.parametrize(
        "change",
        [_deactivate_connector, _leave_organization],
        ids=["inactive", "left-organization"],
    )
    def test_a_change_after_the_entry_check_stops_the_refresh(
        self, user, workspace, oauth_server, monkeypatch, use_async, change
    ):
        org = user.organization
        entry = []
        with restored_workspace_context(
            workspace=workspace, organization=org, user=user
        ):
            connector, tool, params, context = _notes_tool(
                user, workspace, **_due_for_refresh()
            )
            read_now = tool._connector_for_attempt

            def change_after_the_entry_check(attempt_context):
                found = read_now(attempt_context)
                if not entry:
                    # The wrapper's entry check reads the connector first;
                    # the change lands right after it.
                    entry.append(found)
                    change(user, workspace, connector)
                return found

            monkeypatch.setattr(
                tool, "_connector_for_attempt", change_after_the_entry_check
            )

            result = self._execute(tool, use_async)(params, context)

        assert entry[0][1] is None
        assert result.is_error
        assert NO_LONGER_AVAILABLE in result.content
        assert oauth_server.token_requests == []
        assert oauth_server.calls == []

    def test_an_allowed_connector_refreshes_as_before(
        self, user, workspace, oauth_server, use_async
    ):
        org = user.organization
        with restored_workspace_context(
            workspace=workspace, organization=org, user=user
        ):
            connector, tool, params, context = _notes_tool(
                user, workspace, **_due_for_refresh()
            )

            result = self._execute(tool, use_async)(params, context)

        assert result.content == "stored"
        assert len(oauth_server.token_requests) == 1
        assert oauth_server.calls[-1][1:] == ("tools/call", "remember")
        assert set(oauth_server.authorizations) == {f"Bearer {REFRESHED_ACCESS}"}
        assert _stored_tokens(connector) == (REFRESHED_ACCESS, REFRESHED_REFRESH)

    def test_the_check_is_added_only_before_a_refresh(
        self, user, workspace, oauth_server, use_async
    ):
        org = user.organization
        checks = []
        not_due = timezone.now() + timedelta(hours=1)
        with restored_workspace_context(
            workspace=workspace, organization=org, user=user
        ):
            connector, tool, _, context = _notes_tool(
                user, workspace, **_due_for_refresh(expires_at=not_due)
            )
            check = _counting_check(tool, context, use_async, checks)

            first = _proxy_call(tool, connector, context, use_async, check)
            without_refresh = len(checks)
            checks.clear()
            expired = timezone.now() - timedelta(minutes=5)
            MCPConnector.no_workspace_objects.filter(pk=connector.pk).update(
                oauth_token_expires_at=expired
            )
            connector.oauth_token_expires_at = expired

            second = _proxy_call(tool, connector, context, use_async, check)

        assert first["content"] == "stored"
        assert second["content"] == "stored"
        # The refreshed token opens a new session, so both calls send the
        # same requests; the second adds one check, before its refresh.
        assert len(checks) == without_refresh + 1
        assert len(oauth_server.token_requests) == 1


@pytest.mark.django_db(transaction=True)
class TestConnectorsSharingOneURL:
    def _second_workspace(self, user):
        from accounts.models.workspace import Workspace

        return Workspace.objects.create(
            name="Second Notes WS",
            organization=user.organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )

    def _connector(self, user, workspace):
        return MCPConnector.no_workspace_objects.create(
            organization=user.organization,
            workspace=workspace,
            name="Notes",
            server_url=SERVER_URL,
            created_by=user,
        )

    def test_discovery_and_chat_use_a_session_per_connector(
        self, auth_client, user, workspace, mcp_server
    ):
        second_ws = self._second_workspace(user)
        first = self._connector(user, workspace)
        second = self._connector(user, second_ws)
        second_client = WorkspaceAwareAPIClient()
        second_client.force_authenticate(user=user)
        second_client.set_workspace(second_ws)

        resp = auth_client.post(f"{LIST_URL}{first.id}/discover/", {}, format="json")
        assert resp.status_code == 200
        stored = _chat(user, workspace, "remember", value=MARKER)
        assert not stored.is_error
        first_read = _chat(user, workspace, "recall")
        assert not first_read.is_error
        assert first_read.content == MARKER
        assert mcp_server.issued == ["session-1"]

        second_start = len(mcp_server.calls)
        resp = second_client.post(f"{LIST_URL}{second.id}/discover/", {}, format="json")
        assert resp.status_code == 200
        assert mcp_server.issued == ["session-1", "session-2"]

        second_read = _chat(user, second_ws, "recall")
        assert second_read.is_error
        assert NOTHING_STORED in second_read.content
        assert MARKER not in second_read.content

        resp = second_client.post(f"{LIST_URL}{first.id}/discover/", {}, format="json")
        assert resp.status_code == 404

        assert all(
            session_id != "session-1"
            for session_id, _, _ in mcp_server.calls[second_start:]
        )

        again = _chat(user, workspace, "recall")
        assert not again.is_error
        assert again.content == MARKER

    def test_transport_only_edit_opens_new_session_on_new_transport(
        self, auth_client, user, workspace, mcp_server
    ):
        proxy = MCPConnectorProxy()
        connector = MCPConnector.no_workspace_objects.create(
            organization=user.organization,
            workspace=workspace,
            name="Notes",
            server_url=SSE_SERVER_URL,
            transport="streamable_http",
            auth_type="none",
            created_by=user,
        )

        discover_url = f"{LIST_URL}{connector.id}/discover/"
        detail_url = f"{LIST_URL}{connector.id}/"

        resp = auth_client.post(discover_url, {}, format="json")
        assert resp.status_code == 200
        stored = _chat(user, workspace, "remember", value=MARKER)
        assert not stored.is_error
        first_read = _chat(user, workspace, "recall")
        assert not first_read.is_error
        assert first_read.content == MARKER
        assert mcp_server.issued == ["session-1"]
        assert proxy._get_cached_session(connector) == ("session-1", SSE_SERVER_URL)

        edit_resp = auth_client.patch(detail_url, {"transport": "sse"}, format="json")
        assert edit_resp.status_code == 200
        edited = edit_resp.json()["result"]
        assert edited["transport"] == "sse"
        assert edited["is_verified"] is False

        after_edit = len(mcp_server.calls)
        resp = auth_client.post(discover_url, {}, format="json")
        assert resp.status_code == 200
        second_read = _chat(user, workspace, "recall")
        assert second_read.is_error
        assert NOTHING_STORED in second_read.content
        assert MARKER not in second_read.content

        assert mcp_server.issued == ["session-1", "session-2"]
        assert all(
            session_id != "session-1"
            for session_id, _, _ in mcp_server.calls[after_edit:]
        )
        assert all(url == SERVER_URL for url in mcp_server.request_urls[after_edit:])
        connector.refresh_from_db()
        assert proxy._get_cached_session(connector) == ("session-2", SERVER_URL)
        assert len(MCPConnectorProxy._session_cache) == 1


class TestSessionCacheKey:
    def _connector(self, **overrides):
        values = {
            "id": uuid.uuid4(),
            "name": "Notes",
            "server_url": SERVER_URL,
            "transport": "streamable_http",
            "auth_type": "none",
        }
        values.update(overrides)
        return SimpleNamespace(**values)

    def test_sync_calls_keep_a_session_per_connector(self, mcp_server):
        proxy = MCPConnectorProxy()
        first = self._connector()
        second = self._connector()

        proxy.execute_tool_sync(first, "remember", {"value": MARKER})
        assert proxy.execute_tool_sync(first, "recall", {})["content"] == MARKER

        assert proxy.test_connection_sync(second)["success"]
        result = proxy.execute_tool_sync(second, "recall", {})

        assert result["is_error"]
        assert result["content"] == NOTHING_STORED
        assert MARKER not in result["content"]
        assert mcp_server.issued == ["session-1", "session-2"]
        assert proxy._get_cached_session(first)[0] == "session-1"
        assert proxy._get_cached_session(second)[0] == "session-2"

    def test_connector_without_an_id_is_not_cached(self, mcp_server):
        proxy = MCPConnectorProxy()
        connector = self._connector(id=None)

        proxy.execute_tool_sync(connector, "remember", {"value": MARKER})

        assert MCPConnectorProxy._session_cache == {}
        assert proxy._get_cached_session(connector) == (None, None)

    @pytest.mark.parametrize(
        "field,value",
        [
            ("auth_header_value", "second-value"),
            ("auth_header_name", "X-Other-Key"),
            ("auth_type", "api_key"),
        ],
    )
    def test_changed_auth_fields_open_a_new_session(self, mcp_server, field, value):
        from ee.falcon_ai.credentials import encrypt_falcon_token

        proxy = MCPConnectorProxy()
        connector = self._connector(
            auth_type="bearer",
            auth_header_name="X-API-Key",
            auth_header_value=encrypt_falcon_token("first-value"),
        )
        proxy.execute_tool_sync(connector, "remember", {"value": MARKER})
        assert proxy.execute_tool_sync(connector, "recall", {})["content"] == MARKER

        new_value = (
            encrypt_falcon_token(value) if field == "auth_header_value" else value
        )
        setattr(connector, field, new_value)
        result = proxy.execute_tool_sync(connector, "recall", {})

        assert result["is_error"]
        assert result["content"] == NOTHING_STORED
        assert mcp_server.issued == ["session-1", "session-2"]
        assert proxy._get_cached_session(connector)[0] == "session-2"
        assert len(MCPConnectorProxy._session_cache) == 1

    def test_reauthorized_oauth_connector_opens_a_new_session(self, mcp_server):
        proxy = MCPConnectorProxy()
        connector = self._connector(
            auth_type="oauth",
            oauth_access_token=_encode_token("first-access-token"),
            oauth_token_expires_at=None,
        )
        proxy.execute_tool_sync(connector, "remember", {"value": MARKER})
        assert proxy.execute_tool_sync(connector, "recall", {})["content"] == MARKER

        connector.oauth_access_token = _encode_token("second-access-token")
        result = proxy.execute_tool_sync(connector, "recall", {})

        assert result["is_error"]
        assert result["content"] == NOTHING_STORED
        assert mcp_server.issued == ["session-1", "session-2"]
        assert proxy._get_cached_session(connector)[0] == "session-2"

    def test_cache_key_does_not_hold_the_credential(self):
        connector = self._connector(
            auth_type="bearer", auth_header_value="plain-credential"
        )

        key = MCPConnectorProxy._session_cache_key(connector)

        assert all("plain-credential" not in part for part in key)
        assert key == MCPConnectorProxy._session_cache_key(connector)

    def test_unknown_session_is_reopened_sync(self, mcp_server):
        proxy = MCPConnectorProxy()
        connector = self._connector()
        assert proxy.test_connection_sync(connector)["success"]
        mcp_server.sessions.pop("session-1")

        result = proxy.execute_tool_sync(connector, "remember", {"value": MARKER})

        assert not result["is_error"]
        assert mcp_server.issued == ["session-1", "session-2"]
        assert proxy._get_cached_session(connector)[0] == "session-2"
        assert proxy.execute_tool_sync(connector, "recall", {})["content"] == MARKER

    def test_unknown_session_is_reopened_async(self, mcp_server):
        proxy = MCPConnectorProxy()
        connector = self._connector()
        assert proxy.test_connection_sync(connector)["success"]
        mcp_server.sessions.pop("session-1")

        result = async_to_sync(proxy.execute_tool)(
            connector, "remember", {"value": MARKER}
        )

        assert not result["is_error"]
        assert mcp_server.issued == ["session-1", "session-2"]
        assert proxy._get_cached_session(connector)[0] == "session-2"

    def test_rejected_session_is_reopened_only_once(self, mcp_server):
        proxy = MCPConnectorProxy()
        connector = self._connector()
        assert proxy.test_connection_sync(connector)["success"]
        mcp_server.reject_sessions = True

        result = proxy.execute_tool_sync(connector, "recall", {})

        assert result["is_error"]
        assert result["content"] == "MCP tool call failed"
        assert mcp_server.issued == ["session-1", "session-2"]
        initializes = [c for c in mcp_server.calls if c[1] == "initialize"]
        assert len(initializes) == 2
        assert proxy._get_cached_session(connector) == (None, None)

    @pytest.mark.parametrize(
        "initial_transport,new_transport",
        [
            ("streamable_http", "sse"),
            ("sse", "streamable_http"),
        ],
    )
    def test_changed_transport_opens_a_new_session_sync(
        self, mcp_server, initial_transport, new_transport
    ):
        proxy = MCPConnectorProxy()
        connector = self._connector(transport=initial_transport)
        proxy.execute_tool_sync(connector, "remember", {"value": MARKER})
        assert proxy.execute_tool_sync(connector, "recall", {})["content"] == MARKER

        after_edit = len(mcp_server.calls)
        connector.transport = new_transport
        result = proxy.execute_tool_sync(connector, "recall", {})

        assert result["is_error"]
        assert result["content"] == NOTHING_STORED
        assert MARKER not in result["content"]
        assert mcp_server.issued == ["session-1", "session-2"]
        assert all(
            session_id != "session-1"
            for session_id, _, _ in mcp_server.calls[after_edit:]
        )
        assert proxy._get_cached_session(connector)[0] == "session-2"
        assert len(MCPConnectorProxy._session_cache) == 1

    @pytest.mark.parametrize(
        "initial_transport,new_transport",
        [
            ("streamable_http", "sse"),
            ("sse", "streamable_http"),
        ],
    )
    def test_changed_transport_opens_a_new_session_async(
        self, mcp_server, initial_transport, new_transport
    ):
        proxy = MCPConnectorProxy()
        connector = self._connector(transport=initial_transport)
        async_to_sync(proxy.execute_tool)(connector, "remember", {"value": MARKER})
        first_read = async_to_sync(proxy.execute_tool)(connector, "recall", {})
        assert first_read["content"] == MARKER

        after_edit = len(mcp_server.calls)
        connector.transport = new_transport
        result = async_to_sync(proxy.execute_tool)(connector, "recall", {})

        assert result["is_error"]
        assert result["content"] == NOTHING_STORED
        assert MARKER not in result["content"]
        assert mcp_server.issued == ["session-1", "session-2"]
        assert all(
            session_id != "session-1"
            for session_id, _, _ in mcp_server.calls[after_edit:]
        )
        assert proxy._get_cached_session(connector)[0] == "session-2"
        assert len(MCPConnectorProxy._session_cache) == 1

    def test_changed_transport_uses_new_transport_endpoint(self, mcp_server):
        proxy = MCPConnectorProxy()
        connector = self._connector(
            server_url=SSE_SERVER_URL, transport="streamable_http"
        )
        proxy.execute_tool_sync(connector, "remember", {"value": MARKER})
        assert proxy._get_cached_session(connector) == ("session-1", SSE_SERVER_URL)

        after_edit = len(mcp_server.calls)
        connector.transport = "sse"
        result = proxy.execute_tool_sync(connector, "recall", {})

        assert result["is_error"]
        assert result["content"] == NOTHING_STORED
        assert mcp_server.issued == ["session-1", "session-2"]
        assert all(
            session_id != "session-1"
            for session_id, _, _ in mcp_server.calls[after_edit:]
        )
        assert all(url == SERVER_URL for url in mcp_server.request_urls[after_edit:])
        assert proxy._get_cached_session(connector) == ("session-2", SERVER_URL)
        assert len(MCPConnectorProxy._session_cache) == 1

    def test_changed_transport_evicts_old_session_before_new_session_is_cached(
        self, mcp_server
    ):
        proxy = MCPConnectorProxy()
        connector = self._connector(transport="streamable_http")
        proxy.execute_tool_sync(connector, "remember", {"value": MARKER})
        assert proxy._get_cached_session(connector)[0] == "session-1"

        connector.transport = "sse"
        assert proxy._get_cached_session(connector) == (None, None)
        assert MCPConnectorProxy._session_cache == {}

        connector.transport = "streamable_http"
        assert proxy._get_cached_session(connector) == (None, None)
        result = proxy.execute_tool_sync(connector, "recall", {})
        assert result["is_error"]
        assert result["content"] == NOTHING_STORED
        assert mcp_server.issued == ["session-1", "session-2"]
