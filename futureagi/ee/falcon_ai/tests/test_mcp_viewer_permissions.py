"""Workspace viewers receive and execute only explicitly read-only MCP tools.

Connectors carry saved credentials shared across a workspace. Members and admins
with workspace write permission load and run all enabled tools; workspace
viewers only load and execute tools whose MCP annotations explicitly declare
``readOnlyHint=True`` (without ``destructiveHint=True``). Role and annotation
changes are re-checked live before every outbound attempt, including retries and
session fallbacks.
"""

from __future__ import annotations

import json
import threading
import uuid

import httpx
import pytest
from asgiref.sync import async_to_sync
from django.db import connections

from accounts.models import Workspace
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from ai_tools.base import ToolContext
from ee.falcon_ai import mcp_proxy, outbound
from ee.falcon_ai.agent import AgentLoop
from ee.falcon_ai.mcp_proxy import MCPConnectorProxy
from ee.falcon_ai.mcp_tools import MCPToolWrapper, load_mcp_tools
from ee.falcon_ai.models import MCPConnector
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import restored_workspace_context

SERVER_URL = "https://mcp.example.com/mcp"

CONNECTOR_TOOLS = [
    {
        "name": "list_issues",
        "description": "List open issues",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "get_issue",
        "description": "Read a single issue",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True, "destructiveHint": False},
    },
    {
        "name": "create_issue",
        "description": "Create a new issue",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": False},
    },
    {
        "name": "upsert_label",
        "description": "Idempotent write",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": False, "idempotentHint": True},
    },
    {
        "name": "delete_branch",
        "description": "Delete a git branch",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "force_delete",
        "description": "Contradictory annotations",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True, "destructiveHint": True},
    },
    {
        "name": "string_hint",
        "description": "Non-boolean readOnlyHint",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": "true"},
    },
]


class _FakeMCPServer:
    def __init__(self):
        self.sessions: set[str] = set()
        self.calls: list[tuple[str | None, str, str | None]] = []
        self.statuses: list[int] = []
        self.on_call = None

    def handle(self, request):
        body = json.loads(request.content or b"{}")
        method = body.get("method", "")
        session_id = request.headers.get("mcp-session-id")
        tool = (body.get("params") or {}).get("name")
        self.calls.append((session_id, method, tool))

        if method == "initialize":
            sid = f"session-{len(self.sessions) + 1}"
            self.sessions.add(sid)
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": body.get("id"), "result": {}},
                headers={"mcp-session-id": sid},
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        if session_id is None:
            return httpx.Response(400)
        if session_id not in self.sessions:
            return httpx.Response(404)
        if method == "tools/call" and self.statuses:
            if self.on_call is not None:
                _in_thread(self.on_call)
            return httpx.Response(self.statuses.pop(0))
        if method == "tools/call":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body.get("id"),
                    "result": {
                        "content": [{"type": "text", "text": f"ok:{tool}"}],
                        "isError": False,
                    },
                },
            )
        return httpx.Response(400)


def _in_thread(action):
    def _run():
        try:
            action()
        finally:
            connections.close_all()

    worker = threading.Thread(target=_run)
    worker.start()
    worker.join()


@pytest.fixture
def mcp_server(monkeypatch):
    server = _FakeMCPServer()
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

    async def _no_wait(seconds):
        return None

    monkeypatch.setattr(mcp_proxy.asyncio, "sleep", _no_wait)
    monkeypatch.setattr(mcp_proxy.time, "sleep", lambda seconds: None)
    return server


def _workspace_user(organization, workspace_roles: list[tuple[Workspace, str, int]]):
    actor = User.objects.create_user(
        email=f"mcp-actor-{uuid.uuid4().hex}@example.invalid",
        password="Synthetic-mcp-actor-password",
        name="Synthetic MCP Actor",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    org_membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=actor,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    for ws, role, level in workspace_roles:
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=actor,
            workspace=ws,
            defaults={
                "role": role,
                "level": level,
                "is_active": True,
                "organization_membership": org_membership,
            },
        )
    return User.objects.get(pk=actor.pk)


def _connector(organization, workspace, creator):
    return MCPConnector.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        name="Repo",
        server_url=SERVER_URL,
        auth_type="none",
        created_by=creator,
        is_active=True,
        is_verified=True,
        discovered_tools=CONNECTOR_TOOLS,
        enabled_tool_names=[],
    )


def _run_wrapper(tool: MCPToolWrapper, context: ToolContext, *, use_async: bool):
    params = tool.input_model()
    if use_async:
        return async_to_sync(tool.async_execute)(params, context)
    return tool.execute(params, context)


@pytest.mark.django_db(transaction=True)
def test_viewer_only_loads_explicitly_read_only_connector_tools(user, workspace):
    org = user.organization
    _connector(org, workspace, creator=user)
    viewer = _workspace_user(
        org,
        [(workspace, OrganizationRoles.WORKSPACE_VIEWER, Level.WORKSPACE_VIEWER)],
    )
    member = _workspace_user(
        org,
        [(workspace, OrganizationRoles.WORKSPACE_MEMBER, Level.WORKSPACE_MEMBER)],
    )

    with restored_workspace_context(workspace=workspace, organization=org, user=viewer):
        viewer_loaded = [t.name for t in load_mcp_tools(org, workspace, user=viewer)]
        viewer_from_ctx = [t.name for t in load_mcp_tools(org, workspace)]
        viewer_ctx = ToolContext(user=viewer, organization=org, workspace=workspace)
        viewer_agent = AgentLoop(viewer_ctx, None)
        viewer_agent_tools = async_to_sync(viewer_agent._load_mcp_tools)()
        explicit_none = load_mcp_tools(org, workspace, user=None)

    expected_viewer = ["mcp_repo_list_issues", "mcp_repo_get_issue"]
    assert viewer_loaded == expected_viewer
    assert viewer_from_ctx == expected_viewer
    assert [t.name for t in viewer_agent_tools] == expected_viewer
    assert explicit_none == []

    with restored_workspace_context(workspace=workspace, organization=org, user=member):
        member_loaded = [t.name for t in load_mcp_tools(org, workspace, user=member)]
        member_ctx = ToolContext(user=member, organization=org, workspace=workspace)
        member_agent = AgentLoop(member_ctx, None)
        member_agent_tools = async_to_sync(member_agent._load_mcp_tools)()

    expected_member = [f"mcp_repo_{schema['name']}" for schema in CONNECTOR_TOOLS]
    assert member_loaded == expected_member
    assert [t.name for t in member_agent_tools] == expected_member


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
def test_viewer_direct_execution_blocks_write_tools_and_allows_read_only(
    user, workspace, mcp_server, use_async
):
    org = user.organization
    connector = _connector(org, workspace, creator=user)
    viewer = _workspace_user(
        org,
        [(workspace, OrganizationRoles.WORKSPACE_VIEWER, Level.WORKSPACE_VIEWER)],
    )
    member = _workspace_user(
        org,
        [(workspace, OrganizationRoles.WORKSPACE_MEMBER, Level.WORKSPACE_MEMBER)],
    )
    schemas_by_name = {schema["name"]: schema for schema in CONNECTOR_TOOLS}
    viewer_ctx = ToolContext(user=viewer, organization=org, workspace=workspace)
    member_ctx = ToolContext(user=member, organization=org, workspace=workspace)

    with restored_workspace_context(workspace=workspace, organization=org, user=viewer):
        for blocked in (
            "create_issue",
            "upsert_label",
            "delete_branch",
            "force_delete",
            "string_hint",
        ):
            wrapper = MCPToolWrapper(connector, schemas_by_name[blocked])
            result = _run_wrapper(wrapper, viewer_ctx, use_async=use_async)
            assert result.is_error
            assert "no longer available" in result.content
        assert mcp_server.calls == []

        read_wrapper = MCPToolWrapper(connector, schemas_by_name["list_issues"])
        read_result = _run_wrapper(read_wrapper, viewer_ctx, use_async=use_async)
        assert not read_result.is_error
        assert read_result.content == "ok:list_issues"

    mcp_server.calls.clear()
    with restored_workspace_context(workspace=workspace, organization=org, user=member):
        write_wrapper = MCPToolWrapper(connector, schemas_by_name["create_issue"])
        write_result = _run_wrapper(write_wrapper, member_ctx, use_async=use_async)
        assert not write_result.is_error
        assert write_result.content == "ok:create_issue"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("status_code", [503, 404], ids=["retry", "session-fallback"])
def test_member_demoted_to_viewer_blocks_write_retry_and_fallback(
    user, workspace, mcp_server, use_async, status_code
):
    org = user.organization
    _connector(org, workspace, creator=user)
    actor = _workspace_user(
        org,
        [(workspace, OrganizationRoles.WORKSPACE_MEMBER, Level.WORKSPACE_MEMBER)],
    )
    ctx = ToolContext(user=actor, organization=org, workspace=workspace)

    def _demote():
        WorkspaceMembership.no_workspace_objects.filter(
            user_id=actor.id, workspace_id=workspace.id
        ).update(
            role=OrganizationRoles.WORKSPACE_VIEWER,
            level=Level.WORKSPACE_VIEWER,
        )

    with restored_workspace_context(workspace=workspace, organization=org, user=actor):
        tools = load_mcp_tools(org, workspace, user=actor)
        target_name = "upsert_label" if status_code == 503 else "create_issue"
        write_tool = next(t for t in tools if t.name == f"mcp_repo_{target_name}")
        first = _run_wrapper(write_tool, ctx, use_async=use_async)
        assert first.content == f"ok:{target_name}"
        mcp_server.calls.clear()
        mcp_server.statuses = [status_code]
        mcp_server.on_call = _demote

        result = _run_wrapper(write_tool, ctx, use_async=use_async)

    assert result.is_error
    assert "no longer available" in result.content
    assert [c[1] for c in mcp_server.calls] == ["tools/call"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
def test_viewer_blocked_when_read_only_annotation_is_removed_mid_turn(
    user, workspace, mcp_server, use_async
):
    org = user.organization
    connector = _connector(org, workspace, creator=user)
    viewer = _workspace_user(
        org,
        [(workspace, OrganizationRoles.WORKSPACE_VIEWER, Level.WORKSPACE_VIEWER)],
    )
    ctx = ToolContext(user=viewer, organization=org, workspace=workspace)

    def _mark_writable():
        MCPConnector.no_workspace_objects.filter(pk=connector.pk).update(
            discovered_tools=[
                {
                    "name": "list_issues",
                    "description": "Now mutates state",
                    "inputSchema": {"type": "object", "properties": {}},
                    "annotations": {"readOnlyHint": False},
                }
            ]
        )

    with restored_workspace_context(workspace=workspace, organization=org, user=viewer):
        tools = load_mcp_tools(org, workspace, user=viewer)
        read_tool = next(t for t in tools if t.name == "mcp_repo_list_issues")
        first = _run_wrapper(read_tool, ctx, use_async=use_async)
        assert first.content == "ok:list_issues"
        mcp_server.calls.clear()
        mcp_server.statuses = [503]
        mcp_server.on_call = _mark_writable

        result = _run_wrapper(read_tool, ctx, use_async=use_async)

    assert result.is_error
    assert "no longer available" in result.content
    assert [c[1] for c in mcp_server.calls] == ["tools/call"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize(
    ("connector_role", "turn_role"),
    [
        (
            (OrganizationRoles.WORKSPACE_MEMBER, Level.WORKSPACE_MEMBER),
            (OrganizationRoles.WORKSPACE_VIEWER, Level.WORKSPACE_VIEWER),
        ),
        (
            (OrganizationRoles.WORKSPACE_VIEWER, Level.WORKSPACE_VIEWER),
            (OrganizationRoles.WORKSPACE_MEMBER, Level.WORKSPACE_MEMBER),
        ),
    ],
    ids=["viewer-in-turn-workspace", "viewer-in-connector-workspace"],
)
def test_viewer_role_in_either_workspace_blocks_write_tool(
    user, workspace, mcp_server, use_async, connector_role, turn_role
):
    org = user.organization
    turn_workspace = Workspace.no_workspace_objects.create(
        name=f"Second WS {uuid.uuid4().hex[:8]}",
        organization=org,
        created_by=user,
        is_active=True,
        is_default=False,
    )
    connector = _connector(org, workspace, creator=user)
    actor = _workspace_user(
        org,
        [
            (workspace, connector_role[0], connector_role[1]),
            (turn_workspace, turn_role[0], turn_role[1]),
        ],
    )
    schemas_by_name = {schema["name"]: schema for schema in CONNECTOR_TOOLS}
    ctx = ToolContext(user=actor, organization=org, workspace=turn_workspace)

    with restored_workspace_context(workspace=workspace, organization=org, user=actor):
        write_wrapper = MCPToolWrapper(connector, schemas_by_name["create_issue"])
        write_result = _run_wrapper(write_wrapper, ctx, use_async=use_async)
        assert write_result.is_error
        assert "no longer available" in write_result.content
        assert mcp_server.calls == []

        read_wrapper = MCPToolWrapper(connector, schemas_by_name["list_issues"])
        read_result = _run_wrapper(read_wrapper, ctx, use_async=use_async)
        assert not read_result.is_error
        assert read_result.content == "ok:list_issues"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize(
    "read_first", [True, False], ids=["read-before-write", "write-before-read"]
)
def test_a_name_listed_twice_is_read_only_only_when_every_listing_is(
    user, workspace, mcp_server, use_async, read_first
):
    org = user.organization
    connector = _connector(org, workspace, creator=user)
    read_listing = {
        "name": "list_issues",
        "description": "List open issues",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True},
    }
    write_listing = {**read_listing, "annotations": {"readOnlyHint": False}}
    discovered = (
        [read_listing, write_listing] if read_first else [write_listing, read_listing]
    )
    MCPConnector.no_workspace_objects.filter(pk=connector.pk).update(
        discovered_tools=discovered
    )
    connector.refresh_from_db()
    viewer = _workspace_user(
        org,
        [(workspace, OrganizationRoles.WORKSPACE_VIEWER, Level.WORKSPACE_VIEWER)],
    )
    member = _workspace_user(
        org,
        [(workspace, OrganizationRoles.WORKSPACE_MEMBER, Level.WORKSPACE_MEMBER)],
    )
    viewer_ctx = ToolContext(user=viewer, organization=org, workspace=workspace)
    member_ctx = ToolContext(user=member, organization=org, workspace=workspace)

    with restored_workspace_context(workspace=workspace, organization=org, user=viewer):
        assert load_mcp_tools(org, workspace, user=viewer) == []
        wrapper = MCPToolWrapper(connector, read_listing)
        result = _run_wrapper(wrapper, viewer_ctx, use_async=use_async)
        assert result.is_error
        assert "no longer available" in result.content
        assert mcp_server.calls == []

    with restored_workspace_context(workspace=workspace, organization=org, user=member):
        member_names = [t.name for t in load_mcp_tools(org, workspace, user=member)]
        assert member_names == ["mcp_repo_list_issues"]
        wrapper = MCPToolWrapper(connector, read_listing)
        result = _run_wrapper(wrapper, member_ctx, use_async=use_async)
        assert not result.is_error
        assert result.content == "ok:list_issues"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
def test_a_name_listed_twice_both_read_only_loads_once_for_viewer(
    user, workspace, mcp_server, use_async
):
    org = user.organization
    connector = _connector(org, workspace, creator=user)
    first_read = {
        "name": "list_issues",
        "description": "List open issues",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True},
    }
    second_read = {
        **first_read,
        "description": "Duplicate read-only listing",
        "annotations": {"readOnlyHint": True, "destructiveHint": False},
    }
    MCPConnector.no_workspace_objects.filter(pk=connector.pk).update(
        discovered_tools=[first_read, second_read]
    )
    connector.refresh_from_db()
    viewer = _workspace_user(
        org,
        [(workspace, OrganizationRoles.WORKSPACE_VIEWER, Level.WORKSPACE_VIEWER)],
    )
    viewer_ctx = ToolContext(user=viewer, organization=org, workspace=workspace)

    with restored_workspace_context(workspace=workspace, organization=org, user=viewer):
        loaded = load_mcp_tools(org, workspace, user=viewer)
        assert [t.name for t in loaded] == ["mcp_repo_list_issues"]
        result = _run_wrapper(loaded[0], viewer_ctx, use_async=use_async)
        assert not result.is_error
        assert result.content == "ok:list_issues"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
def test_duplicate_tool_names_across_authorized_and_unauthorized_connectors(
    user, workspace, mcp_server, use_async
):
    org = user.organization
    other_workspace = Workspace.no_workspace_objects.create(
        name=f"Restricted WS {uuid.uuid4().hex[:8]}",
        organization=org,
        created_by=user,
        is_active=True,
        is_default=False,
    )
    read_listing = {
        "name": "list_issues",
        "description": "List open issues",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True},
    }
    write_listing = {**read_listing, "annotations": {"readOnlyHint": False}}

    authorized_ro = MCPConnector.no_workspace_objects.create(
        organization=org,
        workspace=workspace,
        name="Alpha",
        server_url=SERVER_URL,
        auth_type="none",
        created_by=user,
        is_active=True,
        is_verified=True,
        discovered_tools=[read_listing],
        enabled_tool_names=[],
    )
    ambiguous_duplicate = MCPConnector.no_workspace_objects.create(
        organization=org,
        workspace=workspace,
        name="Beta",
        server_url=SERVER_URL,
        auth_type="none",
        created_by=user,
        is_active=True,
        is_verified=True,
        discovered_tools=[read_listing, write_listing],
        enabled_tool_names=[],
    )
    unauthorized_ws = MCPConnector.no_workspace_objects.create(
        organization=org,
        workspace=other_workspace,
        name="Gamma",
        server_url=SERVER_URL,
        auth_type="none",
        created_by=user,
        is_active=True,
        is_verified=True,
        discovered_tools=[read_listing],
        enabled_tool_names=[],
    )

    viewer = _workspace_user(
        org,
        [(workspace, OrganizationRoles.WORKSPACE_VIEWER, Level.WORKSPACE_VIEWER)],
    )
    member = _workspace_user(
        org,
        [(workspace, OrganizationRoles.WORKSPACE_MEMBER, Level.WORKSPACE_MEMBER)],
    )
    viewer_ctx = ToolContext(user=viewer, organization=org, workspace=workspace)

    with restored_workspace_context(workspace=workspace, organization=org, user=viewer):
        viewer_tools = load_mcp_tools(org, workspace, user=viewer)
        assert [t.name for t in viewer_tools] == ["mcp_alpha_list_issues"]
        assert viewer_tools[0]._connector.pk == authorized_ro.pk

        for blocked_connector in (ambiguous_duplicate, unauthorized_ws):
            blocked_wrapper = MCPToolWrapper(blocked_connector, read_listing)
            blocked_result = _run_wrapper(
                blocked_wrapper, viewer_ctx, use_async=use_async
            )
            assert blocked_result.is_error
            assert "no longer available" in blocked_result.content
        assert mcp_server.calls == []

        allowed_result = _run_wrapper(viewer_tools[0], viewer_ctx, use_async=use_async)
        assert not allowed_result.is_error
        assert allowed_result.content == "ok:list_issues"

    with restored_workspace_context(workspace=workspace, organization=org, user=member):
        member_tools = load_mcp_tools(org, workspace, user=member)
        assert sorted(t.name for t in member_tools) == [
            "mcp_alpha_list_issues",
            "mcp_beta_list_issues",
        ]
        assert {t._connector.pk for t in member_tools} == {
            authorized_ro.pk,
            ambiguous_duplicate.pk,
        }
