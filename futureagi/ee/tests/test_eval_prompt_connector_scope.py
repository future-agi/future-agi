"""Eval prompts list only MCP connectors and enabled tools the caller can use."""

import json
import uuid
from contextlib import ExitStack
from unittest.mock import patch

import pytest

from accounts.models import Workspace
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from ai_tools.base import ToolContext
from ai_tools.tools.evaluations.evaluate_with_agent import (
    EvaluateWithAgentInput,
    EvaluateWithAgentTool,
)
from ee.agenthub.eval_orchestrator.utils import gather_available_resources
from ee.falcon_ai import mcp_tools
from ee.falcon_ai.models import MCPConnector
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import restored_workspace_context

pytestmark = [pytest.mark.requires_ee, pytest.mark.django_db]

SERVER_URL = "https://mcp.example.com/mcp"

_SCOUT_RESPONSE = json.dumps(
    {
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
            "use_mcp_tools": [],
        },
        "reasoning": "Simple check.",
    }
)

_ORCHESTRATOR_RESPONSE = (
    '<tool_call>{"tool": "submit_result", "params": '
    '{"result": "Passed", "confidence": 0.9, '
    '"explanation": "Checked."}}</tool_call>'
)


def _tool(name: str, description: str) -> dict[str, str]:
    return {"name": name, "description": description}


def _make_workspace(organization, created_by, *, is_default=False, is_active=True):
    return Workspace.no_workspace_objects.create(
        name=f"Eval Prompt WS {uuid.uuid4().hex[:6]}",
        organization=organization,
        created_by=created_by,
        is_default=is_default,
        is_active=is_active,
    )


def _member_of(organization, workspaces):
    """Organization member who can access only ``workspaces``."""
    member = User.objects.create_user(
        email=f"eval-prompt-member-{uuid.uuid4().hex}@example.invalid",
        password="Synthetic-eval-prompt-password",
        name="Synthetic Eval Prompt Member",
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


def _make_connector(
    organization,
    workspace,
    created_by,
    *,
    tools,
    enabled_tool_names=None,
    is_active=True,
    is_verified=True,
):
    return MCPConnector.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        name=f"Connector {uuid.uuid4().hex[:6]}",
        server_url=SERVER_URL,
        created_by=created_by,
        is_active=is_active,
        is_verified=is_verified,
        discovered_tools=tools,
        enabled_tool_names=[] if enabled_tool_names is None else enabled_tool_names,
    )


def _capture_eval_prompts(context, *, direct_execute=False):
    """Run ``EvaluateWithAgentTool`` with stubbed model clients and return
    ``(scout_prompt, orchestrator_prompt)``."""
    scout_prompts: list[str] = []
    orchestrator_prompts: list[str] = []

    def _capture(bucket, reply):
        def _respond(*args, **kwargs):
            messages = kwargs.get("messages") or (args[0] if args else [])
            text = "\n".join(str(msg.get("content", "")) for msg in messages)
            bucket.append(text)
            return reply

        return _respond

    scout_reply = _capture(scout_prompts, _SCOUT_RESPONSE)
    orchestrator_reply = _capture(orchestrator_prompts, _ORCHESTRATOR_RESPONSE)

    with ExitStack() as stack:
        ee_patch = patch("tfc.ee_gating.check_ee_feature", return_value=None)
        stack.enter_context(ee_patch)
        stack.enter_context(
            patch(
                "ai_tools.tools.evaluations.evaluate_with_agent._source_is_visible",
                return_value=True,
            )
        )
        stack.enter_context(
            patch(
                "ai_tools.tools.evaluations.evaluate_with_agent._usage_refusal",
                return_value=None,
            )
        )
        stack.enter_context(
            patch(
                "ee.agenthub.eval_orchestrator.utils.build_input_summary",
                return_value="TRACE: synthetic",
            )
        )
        client_targets = (
            ("ee.agenthub.eval_orchestrator.scout.TuringClient", scout_reply),
            ("ee.agenthub.eval_orchestrator.scout.LLM", scout_reply),
            (
                "ee.agenthub.eval_orchestrator.orchestrator.TuringClient",
                orchestrator_reply,
            ),
            ("ee.agenthub.eval_orchestrator.orchestrator.LLM", orchestrator_reply),
        )
        for path, responder in client_targets:
            client_cls = stack.enter_context(patch(path))
            client_cls.return_value.chat_completion.side_effect = responder
            client_cls.return_value._get_completion_content.side_effect = responder
            client_cls.return_value.token_usage = {}

        raw_params = {
            "source_id": str(uuid.uuid4()),
            "input_scope": "trace",
            "criteria": "Check response quality.",
            "choices": ["Passed", "Failed"],
        }
        tool = EvaluateWithAgentTool()
        if direct_execute:
            result = tool.execute(EvaluateWithAgentInput(**raw_params), context)
        else:
            result = tool.run(raw_params, context)

    assert not result.is_error, result.content
    assert len(scout_prompts) == 1
    assert len(orchestrator_prompts) == 1
    return scout_prompts[0], orchestrator_prompts[0]


class TestEvalPromptConnectorScope:
    """Eval prompts expose only connectors and enabled tools the caller can use."""

    def test_other_default_workspace_connector_absent(self, user, workspace):
        org = user.organization
        member_workspace = _make_workspace(org, user, is_default=False)
        member = _member_of(org, [member_workspace])

        _make_connector(
            org,
            member_workspace,
            user,
            tools=[_tool("allowed_workspace_tool", "Allowed workspace tool")],
        )
        _make_connector(
            org,
            workspace,
            user,
            tools=[
                _tool(
                    "inaccessible_default_tool",
                    "Inaccessible default workspace tool",
                ),
            ],
        )

        context = ToolContext(user=member, organization=org, workspace=member_workspace)
        with restored_workspace_context(
            workspace=member_workspace,
            organization=org,
            user=member,
            no_workspace_access=False,
        ):
            scout_prompt, orchestrator_prompt = _capture_eval_prompts(context)

        for prompt in (scout_prompt, orchestrator_prompt):
            assert "allowed_workspace_tool" in prompt
            assert "Allowed workspace tool" in prompt
            assert "inaccessible_default_tool" not in prompt
            assert "Inaccessible default workspace tool" not in prompt
        assert "### call_mcp_tool" in orchestrator_prompt

    def test_unscoped_member_omits_inaccessible_connector(self, user, workspace):
        org = user.organization
        sibling = _make_workspace(org, user, is_default=False)
        member = _member_of(org, [workspace])

        _make_connector(
            org,
            workspace,
            user,
            tools=[_tool("member_ws_tool", "Member workspace tool")],
        )
        _make_connector(
            org,
            sibling,
            user,
            tools=[_tool("sibling_secret_tool", "Sibling private workspace tool")],
        )

        context = ToolContext(user=member, organization=org, workspace=None)
        with restored_workspace_context(
            workspace=None,
            organization=org,
            user=member,
            no_workspace_access=False,
        ):
            scout_prompt, orchestrator_prompt = _capture_eval_prompts(context)

        # Unbound workspace fails closed for all workspace connectors.
        for prompt in (scout_prompt, orchestrator_prompt):
            assert "member_ws_tool" not in prompt
            assert "sibling_secret_tool" not in prompt
            assert "Sibling private workspace tool" not in prompt

        scoped_context = ToolContext(user=member, organization=org, workspace=workspace)
        with restored_workspace_context(
            workspace=workspace,
            organization=org,
            user=member,
            no_workspace_access=False,
        ):
            scoped_scout, scoped_orch = _capture_eval_prompts(scoped_context)

        for prompt in (scoped_scout, scoped_orch):
            assert "member_ws_tool" in prompt
            assert "sibling_secret_tool" not in prompt
            assert "Sibling private workspace tool" not in prompt

    def test_direct_execute_omits_sibling_workspace_connector(self, user, workspace):
        org = user.organization
        sibling = _make_workspace(org, user, is_default=False)

        _make_connector(
            org,
            workspace,
            user,
            tools=[_tool("active_ws_tool", "Active workspace tool")],
        )
        _make_connector(
            org,
            sibling,
            user,
            tools=[_tool("other_ws_tool", "Other workspace connector tool")],
        )

        context = ToolContext(user=user, organization=org, workspace=workspace)
        with restored_workspace_context(
            workspace=None,
            organization=None,
            user=None,
            no_workspace_access=False,
        ):
            scout_prompt, orchestrator_prompt = _capture_eval_prompts(
                context, direct_execute=True
            )

        for prompt in (scout_prompt, orchestrator_prompt):
            assert "active_ws_tool" in prompt
            assert "other_ws_tool" not in prompt
            assert "Other workspace connector tool" not in prompt

    def test_member_in_inaccessible_ws_sees_no_connectors(self, user, workspace):
        org = user.organization
        sibling = _make_workspace(org, user, is_default=False)
        member = _member_of(org, [workspace])

        _make_connector(
            org,
            sibling,
            user,
            tools=[_tool("sibling_only_tool", "Sibling only connector tool")],
        )

        context = ToolContext(user=member, organization=org, workspace=sibling)
        with restored_workspace_context(
            workspace=sibling,
            organization=org,
            user=member,
            no_workspace_access=False,
        ):
            scout_prompt, orchestrator_prompt = _capture_eval_prompts(context)

        assert "MCP Tools: none connected" in scout_prompt
        for prompt in (scout_prompt, orchestrator_prompt):
            assert "sibling_only_tool" not in prompt
            assert "Sibling only connector tool" not in prompt
        assert "### call_mcp_tool" not in orchestrator_prompt

    @pytest.mark.parametrize(
        "revocation",
        [
            "left-workspace",
            "left-organization",
            "user-inactive",
            "workspace-inactive",
            "no-caller",
        ],
    )
    def test_revoked_or_inactive_caller_sees_no_connectors(
        self, user, workspace, revocation
    ):
        org = user.organization
        member = _member_of(org, [workspace])

        _make_connector(
            org,
            workspace,
            user,
            tools=[_tool("restricted_ws_tool", "Restricted connector tool")],
        )

        caller = member
        if revocation == "left-workspace":
            WorkspaceMembership.no_workspace_objects.filter(
                user_id=member.id, workspace_id=workspace.id
            ).update(is_active=False)
        elif revocation == "left-organization":
            OrganizationMembership.no_workspace_objects.filter(
                user_id=member.id, organization_id=org.id
            ).update(is_active=False)
        elif revocation == "user-inactive":
            User.objects.filter(pk=member.pk).update(is_active=False)
        elif revocation == "workspace-inactive":
            ws_qs = Workspace.no_workspace_objects.filter(id=workspace.id)
            ws_qs.update(is_active=False)
        elif revocation == "no-caller":
            caller = None

        context = ToolContext(user=caller, organization=org, workspace=workspace)
        with restored_workspace_context(
            workspace=workspace,
            organization=org,
            user=caller,
            no_workspace_access=False,
        ):
            scout_prompt, orchestrator_prompt = _capture_eval_prompts(context)

        assert "MCP Tools: none connected" in scout_prompt
        for prompt in (scout_prompt, orchestrator_prompt):
            assert "restricted_ws_tool" not in prompt
            assert "Restricted connector tool" not in prompt
        assert "### call_mcp_tool" not in orchestrator_prompt

    def test_disabled_tool_absent_while_enabled_tool_listed(self, user, workspace):
        org = user.organization
        member = _member_of(org, [workspace])

        _make_connector(
            org,
            workspace,
            user,
            tools=[
                _tool("enabled_eval_tool", "Enabled evaluation helper"),
                _tool("disabled_eval_tool", "Disabled internal helper"),
            ],
            enabled_tool_names=["enabled_eval_tool"],
        )

        context = ToolContext(user=member, organization=org, workspace=workspace)
        scout_prompt, orchestrator_prompt = _capture_eval_prompts(context)

        for prompt in (scout_prompt, orchestrator_prompt):
            assert "enabled_eval_tool" in prompt
            assert "Enabled evaluation helper" in prompt
            assert "disabled_eval_tool" not in prompt
            assert "Disabled internal helper" not in prompt
        assert "### call_mcp_tool" in orchestrator_prompt

    def test_connector_with_no_enabled_tools_hides_mcp_tool(self, user, workspace):
        org = user.organization
        member = _member_of(org, [workspace])

        _make_connector(
            org,
            workspace,
            user,
            tools=[_tool("disabled_only_tool", "Only disabled tool")],
            enabled_tool_names=["previously_removed_tool"],
        )

        context = ToolContext(user=member, organization=org, workspace=workspace)
        scout_prompt, orchestrator_prompt = _capture_eval_prompts(context)

        assert "MCP Tools: none connected" in scout_prompt
        for prompt in (scout_prompt, orchestrator_prompt):
            assert "disabled_only_tool" not in prompt
            assert "Only disabled tool" not in prompt
        assert "### call_mcp_tool" not in orchestrator_prompt

    def test_prompt_uses_shared_enabled_tool_schemas_helper(
        self, user, workspace, monkeypatch
    ):
        org = user.organization
        member = _member_of(org, [workspace])

        _make_connector(
            org,
            workspace,
            user,
            tools=[
                _tool("allowed_by_helper", "Allowed by shared schema helper"),
                _tool("disabled_by_helper", "Filtered by shared schema helper"),
            ],
            enabled_tool_names=[],
        )

        def _filtered_schemas(connector):
            for schema in connector.discovered_tools or []:
                if not isinstance(schema, dict):
                    continue
                if schema.get("name") != "disabled_by_helper":
                    yield schema

        monkeypatch.setattr(mcp_tools, "_enabled_tool_schemas", _filtered_schemas)

        context = ToolContext(user=member, organization=org, workspace=workspace)
        scout_prompt, orchestrator_prompt = _capture_eval_prompts(context)

        for prompt in (scout_prompt, orchestrator_prompt):
            assert "allowed_by_helper" in prompt
            assert "Allowed by shared schema helper" in prompt
            assert "disabled_by_helper" not in prompt
            assert "Filtered by shared schema helper" not in prompt
        assert "### call_mcp_tool" in orchestrator_prompt

    def test_gather_resources_without_user_fails_closed(self, user, workspace):
        org = user.organization
        _make_connector(
            org,
            workspace,
            user,
            tools=[_tool("org_tool", "Org connector tool")],
        )

        with restored_workspace_context(
            workspace=workspace,
            organization=org,
            user=user,
            no_workspace_access=False,
        ):
            resources = gather_available_resources(organization_id=str(org.id))

        assert resources["mcp_tools"] == []

    def test_no_workspace_access_bound_lists_no_connectors(self, user, workspace):
        org = user.organization
        _make_connector(
            org,
            workspace,
            user,
            tools=[_tool("blocked_tool", "Blocked connector tool")],
        )

        context = ToolContext(user=user, organization=org, workspace=None)
        with restored_workspace_context(
            workspace=None,
            organization=org,
            user=user,
            no_workspace_access=True,
        ):
            scout_prompt, orchestrator_prompt = _capture_eval_prompts(context)

        assert "MCP Tools: none connected" in scout_prompt
        for prompt in (scout_prompt, orchestrator_prompt):
            assert "blocked_tool" not in prompt
        assert "### call_mcp_tool" not in orchestrator_prompt

    def test_other_organization_connector_absent(self, user, workspace):
        org = user.organization
        other_org = Organization.objects.create(
            name=f"Other Eval Org {uuid.uuid4().hex[:6]}"
        )
        other_org_ws = _make_workspace(other_org, user, is_default=True)

        _make_connector(
            other_org,
            other_org_ws,
            user,
            tools=[_tool("foreign_org_tool", "Foreign organization connector tool")],
        )

        context = ToolContext(user=user, organization=org, workspace=workspace)
        scout_prompt, orchestrator_prompt = _capture_eval_prompts(context)

        assert "MCP Tools: none connected" in scout_prompt
        for prompt in (scout_prompt, orchestrator_prompt):
            assert "foreign_org_tool" not in prompt
            assert "Foreign organization connector tool" not in prompt
        assert "### call_mcp_tool" not in orchestrator_prompt
