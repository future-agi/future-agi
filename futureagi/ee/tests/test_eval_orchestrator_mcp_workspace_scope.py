"""Workspace scoping tests for EvalOrchestrator MCP connector selection.

``EvalOrchestrator._tool_call_mcp`` and ``gather_available_resources`` must
select Falcon MCP connectors strictly within the caller's current workspace,
never picking a connector from a sibling workspace of the same organization.
"""

import json
import uuid
from unittest.mock import patch

import httpx
import pytest

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from ai_tools.base import ToolContext
from ai_tools.tools.evaluations.evaluate_with_agent import EvaluateWithAgentTool
from ee.agenthub.eval_orchestrator import EvalConfig, EvalOrchestrator
from ee.agenthub.eval_orchestrator.utils import gather_available_resources
from ee.falcon_ai import mcp_proxy, outbound
from ee.falcon_ai.mcp_proxy import MCPConnectorProxy
from ee.falcon_ai.models import MCPConnector
from model_hub.models.develop_dataset import Dataset, Row
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    restored_workspace_context,
    set_workspace_context,
)

pytestmark = [pytest.mark.requires_ee, pytest.mark.django_db]

WS_A_HOST = "ws-a.example.com"
WS_B_HOST = "ws-b.example.com"
DEFAULT_HOST = "default.example.com"
WS_A_URL = f"https://{WS_A_HOST}/mcp"
WS_B_URL = f"https://{WS_B_HOST}/mcp"
DEFAULT_URL = f"https://{DEFAULT_HOST}/mcp"


class _ScriptedMCPServer:
    """In-memory streamable-HTTP MCP server recording which host was called."""

    def __init__(self):
        self.called_hosts: list[str] = []
        self.tool_calls: list[tuple[str, str, dict]] = []
        self._sessions: set[str] = set()

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else {}
        method = body.get("method", "")
        host = request.url.host
        session_id = request.headers.get("mcp-session-id")

        if method == "initialize":
            new_session = f"sess-{uuid.uuid4().hex[:8]}"
            self._sessions.add(new_session)
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": body.get("id"), "result": {}},
                headers={"mcp-session-id": new_session},
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        if session_id is None:
            return httpx.Response(400)
        if session_id not in self._sessions:
            return httpx.Response(404)

        if method == "tools/call":
            params = body.get("params") or {}
            tool_name = params.get("name", "")
            arguments = params.get("arguments") or {}
            self.called_hosts.append(host)
            self.tool_calls.append((host, tool_name, arguments))
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body.get("id"),
                    "result": {
                        "content": [{"type": "text", "text": f"from-{host}"}],
                        "isError": False,
                    },
                },
            )
        return httpx.Response(400)


@pytest.fixture
def scripted_server(monkeypatch):
    server = _ScriptedMCPServer()
    transport = httpx.MockTransport(server.handle)
    monkeypatch.setattr(MCPConnectorProxy, "_session_cache", {})
    monkeypatch.setattr(
        outbound,
        "client",
        lambda timeout: httpx.Client(transport=transport),
    )
    monkeypatch.setattr(mcp_proxy.time, "sleep", lambda seconds: None)
    return server


@pytest.fixture(autouse=True)
def stub_orchestrator_clients():
    with (
        patch("ee.agenthub.eval_orchestrator.orchestrator.TuringClient") as turing_cls,
        patch("ee.agenthub.eval_orchestrator.orchestrator.LLM") as llm_cls,
    ):
        turing_cls.return_value.token_usage = {}
        llm_cls.return_value.token_usage = {}
        yield turing_cls.return_value, llm_cls.return_value


def _create_workspace(organization, creator, *, name, is_default=False):
    clear_workspace_context()
    return Workspace.no_workspace_objects.create(
        name=f"{name}-{uuid.uuid4().hex[:8]}",
        organization=organization,
        is_default=is_default,
        is_active=True,
        created_by=creator,
    )


def _create_workspace_member(organization, workspace):
    member = User.objects.create_user(
        email=f"eval-ws-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Workspace Member",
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
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=member,
        workspace=workspace,
        defaults={
            "role": OrganizationRoles.WORKSPACE_MEMBER,
            "level": Level.WORKSPACE_MEMBER,
            "organization_membership": org_membership,
            "is_active": True,
        },
    )
    return member


def _create_connector(
    organization,
    workspace,
    user,
    *,
    name,
    server_url,
    tools,
    enabled=None,
):
    clear_workspace_context()
    return MCPConnector.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        created_by=user,
        name=f"{name}-{uuid.uuid4().hex[:6]}",
        server_url=server_url,
        transport="streamable_http",
        auth_type="none",
        is_active=True,
        is_verified=True,
        discovered_tools=tools,
        enabled_tool_names=enabled or [],
    )


def _make_orchestrator(organization, workspace, *, user, tool_names):
    available = {
        "knowledge_bases": [],
        "feedback_count": 0,
        "mcp_tools": [
            {"name": name, "description": f"Tool {name}"} for name in tool_names
        ],
    }
    config = EvalConfig(
        criteria="Check the response.",
        input_scope="dataset_row",
        source_id=str(uuid.uuid4()),
        available_resources=available,
        organization_id=str(organization.id),
        user=user,
        workspace=workspace,
    )
    return EvalOrchestrator(
        eval_config=config,
        scout_brief={"available_resources": available},
    )


def test_sibling_and_default_workspace_connectors_are_never_selected(
    organization, workspace, user, scripted_server
):
    clear_workspace_context()
    ws_a = _create_workspace(organization, user, name="WS-A")
    ws_b = _create_workspace(organization, user, name="WS-B")

    _create_connector(
        organization,
        ws_b,
        user,
        name="WS-B-MCP",
        server_url=WS_B_URL,
        tools=[{"name": "lookup", "description": "Sibling lookup"}],
    )
    _create_connector(
        organization,
        workspace,
        user,
        name="Default-MCP",
        server_url=DEFAULT_URL,
        tools=[{"name": "default_lookup", "description": "Default lookup"}],
    )

    clear_workspace_context()
    # Non-default ws_a cannot invoke ws_b's or default workspace's connector.
    orch_a = _make_orchestrator(
        organization,
        ws_a,
        user=user,
        tool_names=["lookup", "default_lookup"],
    )
    sibling_outcome = orch_a._tool_call_mcp("lookup", {"q": "hello"})
    assert sibling_outcome["result"]["is_error"] is True
    assert "no longer available" in sibling_outcome["result"]["content"]

    default_outcome = orch_a._tool_call_mcp("default_lookup", {"q": "hello"})
    assert default_outcome["result"]["is_error"] is True
    assert "no longer available" in default_outcome["result"]["content"]

    # Default workspace cannot invoke non-default ws_b's connector either.
    orch_default = _make_orchestrator(
        organization, workspace, user=user, tool_names=["lookup"]
    )
    from_default = orch_default._tool_call_mcp("lookup", {"q": "hello"})
    assert from_default["result"]["is_error"] is True
    assert "no longer available" in from_default["result"]["content"]
    assert scripted_server.called_hosts == []


def test_same_tool_name_across_workspaces_picks_only_current_workspace(
    organization, user, scripted_server
):
    clear_workspace_context()
    ws_a = _create_workspace(organization, user, name="WS-A")
    ws_b = _create_workspace(organization, user, name="WS-B")
    shared_tools = [{"name": "lookup", "description": "Shared lookup"}]

    # Create ws_a first and ws_b second so ws_b sorts first under -created_at.
    _create_connector(
        organization,
        ws_a,
        user,
        name="WS-A-MCP",
        server_url=WS_A_URL,
        tools=shared_tools,
    )
    _create_connector(
        organization,
        ws_b,
        user,
        name="WS-B-MCP",
        server_url=WS_B_URL,
        tools=shared_tools,
    )

    # Cleared ambient context: ws_a must pick ws_a's connector, never ws_b's.
    clear_workspace_context()
    orch_a = _make_orchestrator(organization, ws_a, user=user, tool_names=["lookup"])
    outcome = orch_a._tool_call_mcp("lookup", {"q": "first"})
    assert outcome["result"]["is_error"] is False
    assert outcome["result"]["content"] == f"from-{WS_A_HOST}"
    assert scripted_server.called_hosts == [WS_A_HOST]

    # Even if ambient context is set to ws_b, explicit eval_config.workspace=ws_a
    # must strictly pick ws_a's connector.
    scripted_server.called_hosts.clear()
    try:
        set_workspace_context(workspace=ws_b, organization=organization, user=user)
        outcome_poisoned = orch_a._tool_call_mcp("lookup", {"q": "second"})
    finally:
        clear_workspace_context()

    assert outcome_poisoned["result"]["is_error"] is False
    assert outcome_poisoned["result"]["content"] == f"from-{WS_A_HOST}"
    assert scripted_server.called_hosts == [WS_A_HOST]


def test_evaluate_with_agent_scopes_discovery_and_mcp_execution_to_workspace(
    organization, user, scripted_server, stub_orchestrator_clients
):
    clear_workspace_context()
    ws_a = _create_workspace(organization, user, name="WS-A")
    ws_b = _create_workspace(organization, user, name="WS-B")
    member_a = _create_workspace_member(organization, ws_a)

    # Real PostgreSQL dataset row owned by ws_a.
    dataset_a = Dataset.no_workspace_objects.create(
        name=f"DS-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=ws_a,
    )
    row_a = Row.no_workspace_objects.create(dataset=dataset_a, order=0)

    # Create ws_a connector first, then newer ws_b connector with overlapping tool
    # plus a sibling-only tool.
    _create_connector(
        organization,
        ws_a,
        user,
        name="WS-A-MCP",
        server_url=WS_A_URL,
        tools=[
            {"name": "shared_lookup", "description": "WS-A lookup"},
            {"name": "ws_a_only", "description": "WS-A private tool"},
        ],
    )
    _create_connector(
        organization,
        ws_b,
        user,
        name="WS-B-MCP",
        server_url=WS_B_URL,
        tools=[
            {"name": "shared_lookup", "description": "WS-B lookup"},
            {"name": "ws_b_only", "description": "WS-B private tool"},
        ],
    )

    turing_client, llm_client = stub_orchestrator_clients
    turn_replies = [
        '<tool_call>{"tool": "call_mcp_tool", "params": '
        '{"tool_name": "shared_lookup", "params": {"q": "verify"}}}</tool_call>',
        '<tool_call>{"tool": "submit_result", "params": '
        '{"result": "Passed", "confidence": 0.95, '
        '"explanation": "Verified via workspace MCP."}}</tool_call>',
    ]
    call_index = {"value": 0}

    def _next_reply(*args, **kwargs):
        reply = turn_replies[call_index["value"]]
        call_index["value"] += 1
        return reply

    turing_client.chat_completion.side_effect = _next_reply
    llm_client._get_completion_content.side_effect = _next_reply

    captured_resources = {}
    scout_brief = {
        "complexity": "simple",
        "recommended_model": "flash",
        "criteria_needs_formalization": False,
        "data_plan": {
            "sufficient": True,
            "needs_drill_down": [],
            "relevant_areas": [],
        },
        "resource_plan": {
            "use_kb": False,
            "kb_query_hints": [],
            "use_feedback": False,
            "use_mcp_tools": ["shared_lookup"],
        },
        "reasoning": "Call shared_lookup.",
    }

    def _capture_scout_run(*args, **kwargs):
        captured_resources["available"] = kwargs.get("available_resources")
        return dict(scout_brief)

    context_a = ToolContext(user=member_a, organization=organization, workspace=ws_a)
    clear_workspace_context()
    with (
        patch("tfc.ee_gating.check_ee_feature", return_value=None),
        patch(
            "ai_tools.tools.evaluations.evaluate_with_agent._usage_refusal",
            return_value=None,
        ),
        patch("ee.agenthub.eval_orchestrator.EvalScout") as scout_cls,
    ):
        scout_cls.return_value.run.side_effect = _capture_scout_run
        scout_cls.return_value.billable_usage.return_value = []
        tool_result = EvaluateWithAgentTool().run(
            {
                "source_id": str(row_a.id),
                "input_scope": "dataset_row",
                "criteria": "Verify answer.",
                "choices": ["Passed", "Failed"],
            },
            context_a,
        )

    assert not tool_result.is_error, tool_result.content
    assert tool_result.data["result"] == "Passed"
    assert "mcp" in tool_result.data["resources_used"]

    # Discovery exposed only ws_a's tools — never ws_b_only.
    discovered_names = {
        tool["name"] for tool in captured_resources["available"]["mcp_tools"]
    }
    assert discovered_names == {"shared_lookup", "ws_a_only"}

    # Execution routed strictly to ws_a's MCP server — never ws_b's.
    assert scripted_server.called_hosts == [WS_A_HOST]
    assert scripted_server.tool_calls == [
        (WS_A_HOST, "shared_lookup", {"q": "verify"}),
    ]


def test_missing_or_cross_org_workspace_fails_closed(
    organization, user, scripted_server
):
    clear_workspace_context()
    ws_a = _create_workspace(organization, user, name="WS-A")
    _create_connector(
        organization,
        ws_a,
        user,
        name="WS-A-MCP",
        server_url=WS_A_URL,
        tools=[{"name": "lookup", "description": "WS-A lookup"}],
    )

    other_org = Organization.objects.create(name=f"Other Org {uuid.uuid4().hex[:8]}")
    other_ws = _create_workspace(other_org, user, name="WS-OtherOrg")

    clear_workspace_context()
    # Discovery with no workspace or a cross-org workspace returns no tools.
    no_ws_resources = gather_available_resources(
        organization_id=str(organization.id), user=user
    )
    assert no_ws_resources["mcp_tools"] == []

    cross_org_resources = gather_available_resources(
        organization_id=str(organization.id),
        user=user,
        workspace=other_ws,
    )
    assert cross_org_resources["mcp_tools"] == []

    # Discovery with marked no_workspace_access fails closed.
    with restored_workspace_context(
        workspace=None,
        organization=organization,
        no_workspace_access=True,
    ):
        marked_resources = gather_available_resources(
            organization_id=str(organization.id),
            user=user,
        )
    assert marked_resources["mcp_tools"] == []

    # Positive control: explicit ws_a discovers ws_a's tool even if ambient is ws_b.
    ws_b = _create_workspace(organization, user, name="WS-B")
    with restored_workspace_context(workspace=ws_b, organization=organization):
        ws_a_resources = gather_available_resources(
            organization_id=str(organization.id),
            user=user,
            workspace=ws_a,
        )
    assert [tool["name"] for tool in ws_a_resources["mcp_tools"]] == ["lookup"]

    # Orchestrator with no workspace or cross-org workspace refuses MCP calls.
    for bad_ws in (None, other_ws):
        orch = _make_orchestrator(
            organization, bad_ws, user=user, tool_names=["lookup"]
        )
        outcome = orch._tool_call_mcp("lookup", {"q": "blocked"})
        assert outcome["result"]["is_error"] is True
        assert "no longer available" in outcome["result"]["content"]
    assert scripted_server.called_hosts == []
