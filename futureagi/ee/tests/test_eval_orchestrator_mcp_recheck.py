"""EvalOrchestrator MCP tool calls recheck connector settings and caller
access before every outbound request."""

import json
import threading
import uuid
from unittest.mock import patch

import httpx
import pytest
from django.db import connections

from accounts.models import Workspace
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from ai_tools.base import ToolContext
from ai_tools.tools.evaluations.evaluate_with_agent import EvaluateWithAgentTool
from ee.agenthub.eval_orchestrator import EvalConfig, EvalOrchestrator
from ee.falcon_ai import mcp_proxy, outbound
from ee.falcon_ai.mcp_proxy import MCPConnectorProxy
from ee.falcon_ai.models import MCPConnector
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import restored_workspace_context

pytestmark = [pytest.mark.requires_ee, pytest.mark.django_db(transaction=True)]

SERVER_URL = "https://mcp.example.com/mcp"
FALLBACK_BASE_URL = "https://mcp.example.com"
MARKER = "eval-mcp-marker"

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

AVAILABLE_RESOURCES = {
    "knowledge_bases": [],
    "feedback_count": 0,
    "mcp_tools": [
        {"name": "remember", "description": "Keep a value in this session"},
    ],
}


def _in_thread(action):
    def run():
        try:
            action()
        finally:
            connections.close_all()

    worker = threading.Thread(target=run)
    worker.start()
    worker.join()


class _ScriptedMCPServer:
    """In-memory MCP server that records calls and runs mid-call mutations."""

    def __init__(self):
        self.sessions = {}
        self.issued = []
        self.calls = []
        self.urls = []
        self.tool_args = []
        self.statuses = []
        self.on_call = None
        self.on_method = {}
        self.fail_url = None
        self.on_url = None

    def handle(self, request):
        body = json.loads(request.content or b"{}")
        method = body.get("method")
        session_id = request.headers.get("mcp-session-id")
        params = body.get("params") or {}
        tool = params.get("name")
        url = str(request.url)

        if self.fail_url and url == self.fail_url:
            self.urls.append(url)
            self.calls.append((session_id, method, tool))
            if self.on_url:
                _in_thread(self.on_url)
            return httpx.Response(502)

        if method in self.on_method:
            _in_thread(self.on_method[method])

        if method == "tools/call" and session_id in self.sessions and self.statuses:
            self.urls.append(url)
            self.calls.append((session_id, method, tool))
            if self.on_call:
                _in_thread(self.on_call)
            return httpx.Response(self.statuses.pop(0))

        self.urls.append(url)
        self.calls.append((session_id, method, tool))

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
        if session_id not in self.sessions:
            return httpx.Response(404)

        store = self.sessions[session_id]
        if method == "tools/call" and tool == "remember":
            arguments = params.get("arguments") or {}
            self.tool_args.append(arguments)
            store["value"] = arguments.get("value", "")
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body.get("id"),
                    "result": {
                        "content": [{"type": "text", "text": "stored"}],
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
        outbound, "client", lambda timeout: httpx.Client(transport=transport)
    )
    monkeypatch.setattr(mcp_proxy.time, "sleep", lambda seconds: None)
    return server


@pytest.fixture(autouse=True)
def stub_orchestrator_clients():
    with (
        patch(
            "ee.agenthub.eval_orchestrator.orchestrator.TuringClient"
        ) as turing_cls,
        patch("ee.agenthub.eval_orchestrator.orchestrator.LLM") as llm_cls,
    ):
        turing_cls.return_value.token_usage = {}
        llm_cls.return_value.token_usage = {}
        yield turing_cls.return_value, llm_cls.return_value


def _make_connector(user, workspace, server_url=SERVER_URL):
    return MCPConnector.objects.create(
        organization=user.organization,
        workspace=workspace,
        name=f"Notes-{uuid.uuid4().hex[:6]}",
        server_url=server_url,
        created_by=user,
        is_verified=True,
        discovered_tools=TOOLS,
        enabled_tool_names=[],
    )


def _make_orchestrator(user, workspace, organization=None):
    org = organization or user.organization
    config = EvalConfig(
        criteria="Check the response.",
        input_scope="trace",
        source_id=str(uuid.uuid4()),
        available_resources=AVAILABLE_RESOURCES,
        organization_id=str(org.id),
        workspace=workspace,
        user=user,
    )
    brief = {"available_resources": AVAILABLE_RESOURCES}
    return EvalOrchestrator(eval_config=config, scout_brief=brief)


def _member_of(organization, workspaces):
    member = User.objects.create_user(
        email=f"eval-mcp-member-{uuid.uuid4().hex}@example.invalid",
        password="Synthetic-eval-mcp-password",
        name="Synthetic Eval MCP Member",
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
    for ws in workspaces:
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=member,
            workspace=ws,
            defaults={
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "level": Level.WORKSPACE_MEMBER,
                "is_active": True,
                "organization_membership": org_membership,
            },
        )
    return User.objects.get(pk=member.pk)


def _deactivate_connector(caller, workspace, connector):
    MCPConnector.no_workspace_objects.filter(pk=connector.pk).update(
        is_active=False,
    )


def _unverify_connector(caller, workspace, connector):
    MCPConnector.no_workspace_objects.filter(pk=connector.pk).update(
        is_verified=False,
    )


def _disable_tool(caller, workspace, connector):
    MCPConnector.no_workspace_objects.filter(pk=connector.pk).update(
        enabled_tool_names=["recall"]
    )


def _remove_discovered_tool(caller, workspace, connector):
    MCPConnector.no_workspace_objects.filter(pk=connector.pk).update(
        discovered_tools=[TOOLS[1]]
    )


def _leave_organization(caller, workspace, connector):
    OrganizationMembership.no_workspace_objects.filter(
        user_id=caller.id, organization_id=connector.organization_id
    ).update(is_active=False)


def _leave_workspace(caller, workspace, connector):
    WorkspaceMembership.no_workspace_objects.filter(
        user_id=caller.id, workspace_id=workspace.id
    ).update(is_active=False)


def _close_workspace(caller, workspace, connector):
    Workspace.no_workspace_objects.filter(id=workspace.id).update(is_active=False)


def _deactivate_user(caller, workspace, connector):
    User.objects.filter(pk=caller.pk).update(is_active=False)


CHANGES = [
    _deactivate_connector,
    _unverify_connector,
    _disable_tool,
    _remove_discovered_tool,
    _leave_organization,
    _leave_workspace,
    _close_workspace,
    _deactivate_user,
]
CHANGE_IDS = [
    "connector-inactive",
    "connector-unverified",
    "tool-disabled",
    "tool-undiscovered",
    "left-organization",
    "left-workspace",
    "workspace-closed",
    "user-inactive",
]


class TestEvalOrchestratorMCPRecheck:
    def test_first_attempt_and_allowed_retry_are_sent(
        self, user, workspace, scripted_server
    ):
        org = user.organization
        with restored_workspace_context(
            workspace=workspace, organization=org, user=user
        ):
            _make_connector(user, workspace)
            orchestrator = _make_orchestrator(user, workspace)

            first = orchestrator._tool_call_mcp("remember", {"value": MARKER})
            assert first["result"]["is_error"] is False
            assert first["result"]["content"] == "stored"
            assert "mcp" in orchestrator._resources_used

            scripted_server.calls.clear()
            scripted_server.statuses = [503]
            retried = orchestrator._tool_call_mcp("remember", {"value": MARKER})

        assert retried["result"]["is_error"] is False
        assert retried["result"]["content"] == "stored"
        assert [c[1] for c in scripted_server.calls] == ["tools/call", "tools/call"]

    def test_missing_caller_is_refused_without_sending(
        self, user, workspace, scripted_server
    ):
        org = user.organization
        with restored_workspace_context(
            workspace=workspace, organization=org, user=user
        ):
            _make_connector(user, workspace)
            orchestrator = _make_orchestrator(None, workspace, organization=org)

            outcome = orchestrator._tool_call_mcp("remember", {"value": MARKER})

        assert outcome["result"]["is_error"] is True
        assert "no longer available" in outcome["result"]["content"]
        assert "mcp" not in orchestrator._resources_used
        assert scripted_server.calls == []

    @pytest.mark.parametrize("change", CHANGES, ids=CHANGE_IDS)
    def test_first_attempt_after_change_is_not_sent(
        self, user, workspace, scripted_server, change
    ):
        org = user.organization
        member = _member_of(org, [workspace])
        with restored_workspace_context(
            workspace=workspace, organization=org, user=member
        ):
            connector = _make_connector(user, workspace)
            orchestrator = _make_orchestrator(member, workspace)
            change(member, workspace, connector)

            outcome = orchestrator._tool_call_mcp("remember", {"value": MARKER})

        assert outcome["result"]["is_error"] is True
        assert "no longer available" in outcome["result"]["content"]
        assert "mcp" not in orchestrator._resources_used
        assert scripted_server.calls == []

    @pytest.mark.parametrize("change", CHANGES, ids=CHANGE_IDS)
    def test_retry_after_change_is_not_sent(
        self, user, workspace, scripted_server, change
    ):
        org = user.organization
        member = _member_of(org, [workspace])
        with restored_workspace_context(
            workspace=workspace, organization=org, user=member
        ):
            connector = _make_connector(user, workspace)
            orchestrator = _make_orchestrator(member, workspace)
            first = orchestrator._tool_call_mcp("remember", {"value": MARKER})
            assert first["result"]["content"] == "stored"

            scripted_server.calls.clear()
            scripted_server.statuses = [503]
            scripted_server.on_call = lambda: change(member, workspace, connector)

            outcome = orchestrator._tool_call_mcp("remember", {"value": MARKER})

        assert outcome["result"]["is_error"] is True
        assert "no longer available" in outcome["result"]["content"]
        assert [c[1] for c in scripted_server.calls] == ["tools/call"]

    @pytest.mark.parametrize(
        "change",
        [_disable_tool, _leave_organization, _leave_workspace, _close_workspace],
        ids=[
            "tool-disabled",
            "left-organization",
            "left-workspace",
            "workspace-closed",
        ],
    )
    def test_session_fallback_after_change_is_not_sent(
        self, user, workspace, scripted_server, change
    ):
        org = user.organization
        member = _member_of(org, [workspace])
        with restored_workspace_context(
            workspace=workspace, organization=org, user=member
        ):
            connector = _make_connector(user, workspace)
            orchestrator = _make_orchestrator(member, workspace)
            first = orchestrator._tool_call_mcp("remember", {"value": MARKER})
            assert first["result"]["content"] == "stored"

            scripted_server.calls.clear()
            scripted_server.statuses = [404]
            scripted_server.on_call = lambda: change(member, workspace, connector)

            outcome = orchestrator._tool_call_mcp("remember", {"value": MARKER})

        assert outcome["result"]["is_error"] is True
        assert "no longer available" in outcome["result"]["content"]
        assert [c[1] for c in scripted_server.calls] == ["tools/call"]
        assert scripted_server.issued == ["session-1"]

    @pytest.mark.parametrize(
        "change",
        [_disable_tool, _leave_organization],
        ids=["tool-disabled", "left-organization"],
    )
    def test_fallback_endpoint_after_change_is_not_sent(
        self, user, workspace, scripted_server, change
    ):
        org = user.organization
        member = _member_of(org, [workspace])
        with restored_workspace_context(
            workspace=workspace, organization=org, user=member
        ):
            connector = _make_connector(
                user,
                workspace,
                server_url=FALLBACK_BASE_URL,
            )
            orchestrator = _make_orchestrator(member, workspace)
            scripted_server.fail_url = FALLBACK_BASE_URL
            scripted_server.on_url = lambda: change(member, workspace, connector)

            outcome = orchestrator._tool_call_mcp("remember", {"value": MARKER})

        assert outcome["result"]["is_error"] is True
        assert "no longer available" in outcome["result"]["content"]
        assert scripted_server.urls == [FALLBACK_BASE_URL]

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
        "change",
        [_disable_tool, _leave_organization, _leave_workspace],
        ids=["tool-disabled", "left-organization", "left-workspace"],
    )
    def test_new_session_requests_are_each_checked(
        self, user, workspace, scripted_server, change, step, sent
    ):
        org = user.organization
        member = _member_of(org, [workspace])
        with restored_workspace_context(
            workspace=workspace, organization=org, user=member
        ):
            connector = _make_connector(user, workspace)
            orchestrator = _make_orchestrator(member, workspace)
            scripted_server.on_method[step] = lambda: change(
                member, workspace, connector
            )

            outcome = orchestrator._tool_call_mcp("remember", {"value": MARKER})

        assert outcome["result"]["is_error"] is True
        assert "no longer available" in outcome["result"]["content"]
        assert [c[1] for c in scripted_server.calls] == sent

    def test_retry_after_losing_eval_workspace_is_not_sent(
        self, user, workspace, scripted_server
    ):
        org = user.organization
        eval_workspace = Workspace.no_workspace_objects.create(
            name=f"Eval Default {uuid.uuid4().hex[:6]}",
            organization=org,
            created_by=user,
            is_active=True,
            is_default=True,
        )
        member = _member_of(org, [workspace, eval_workspace])
        with restored_workspace_context(
            workspace=eval_workspace, organization=org, user=member
        ):
            connector = _make_connector(user, workspace)
            orchestrator = _make_orchestrator(member, eval_workspace)
            first = orchestrator._tool_call_mcp("remember", {"value": MARKER})
            assert first["result"]["content"] == "stored"

            scripted_server.calls.clear()
            scripted_server.statuses = [503]
            scripted_server.on_call = lambda: _leave_workspace(
                member, eval_workspace, connector
            )

            outcome = orchestrator._tool_call_mcp("remember", {"value": MARKER})

        assert outcome["result"]["is_error"] is True
        assert "no longer available" in outcome["result"]["content"]
        assert [c[1] for c in scripted_server.calls] == ["tools/call"]

    def test_sibling_workspace_connector_is_not_callable(
        self, user, workspace, scripted_server
    ):
        org = user.organization
        sibling = Workspace.no_workspace_objects.create(
            name=f"Sibling {uuid.uuid4().hex[:6]}",
            organization=org,
            created_by=user,
            is_active=True,
            is_default=False,
        )
        with restored_workspace_context(
            workspace=None, organization=org, user=user, no_workspace_access=False
        ):
            _make_connector(user, workspace)
            orchestrator = _make_orchestrator(user, sibling)

            outcome = orchestrator._tool_call_mcp("remember", {"value": MARKER})

        assert outcome["result"]["is_error"] is True
        assert "no longer available" in outcome["result"]["content"]
        assert scripted_server.calls == []

    def test_long_run_via_evaluate_with_agent_blocks_after_midrun_access_loss(
        self, user, workspace, scripted_server, stub_orchestrator_clients
    ):
        org = user.organization
        member = _member_of(org, [workspace])
        connector = _make_connector(user, workspace)
        turing_client, llm_client = stub_orchestrator_clients

        seen_messages = []
        turn_replies = [
            '<tool_call>{"tool": "call_mcp_tool", "params": '
            '{"tool_name": "remember", "params": {"value": "turn-1"}}}</tool_call>',
            '<tool_call>{"tool": "call_mcp_tool", "params": '
            '{"tool_name": "remember", "params": {"value": "turn-2"}}}</tool_call>',
            '<tool_call>{"tool": "submit_result", "params": '
            '{"result": "Passed", "confidence": 0.9, '
            '"explanation": "Done after tool ended."}}</tool_call>',
        ]

        def next_reply(*args, **kwargs):
            messages = kwargs.get("messages") or []
            seen_messages.append([dict(m) for m in messages])
            turn_index = len(seen_messages) - 1
            if turn_index == 1:
                _leave_workspace(member, workspace, connector)
            return turn_replies[turn_index]

        turing_client.chat_completion.side_effect = next_reply
        llm_client._get_completion_content.side_effect = next_reply

        context = ToolContext(user=member, organization=org, workspace=workspace)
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
                "use_mcp_tools": ["remember"],
            },
            "reasoning": "Use remember tool.",
        }

        with (
            patch("tfc.ee_gating.check_ee_feature", return_value=None),
            patch(
                "ai_tools.tools.evaluations.evaluate_with_agent._source_is_visible",
                return_value=True,
            ),
            patch(
                "ai_tools.tools.evaluations.evaluate_with_agent._usage_refusal",
                return_value=None,
            ),
            patch(
                "ee.agenthub.eval_orchestrator.utils.build_input_summary",
                return_value="TRACE: synthetic",
            ),
            patch("ee.agenthub.eval_orchestrator.EvalScout") as scout_cls,
        ):
            scout_cls.return_value.run.return_value = dict(scout_brief)
            scout_cls.return_value.billable_usage.return_value = []
            tool_result = EvaluateWithAgentTool().run(
                {
                    "source_id": str(uuid.uuid4()),
                    "input_scope": "trace",
                    "criteria": "Verify response.",
                    "choices": ["Passed", "Failed"],
                },
                context,
            )

        assert not tool_result.is_error, tool_result.content
        assert tool_result.data["result"] == "Passed"
        assert scripted_server.tool_args == [{"value": "turn-1"}]
        turn_two_result = seen_messages[2][-1]["content"]
        assert "no longer available" in turn_two_result
        assert '"is_error": true' in turn_two_result
