"""Agent evaluator MCP connector tools load only for a resolved caller scope.

When the evaluator's tool context has no resolved user, organization, or
workspace (no actor, inactive user, non-member, or inaccessible workspace),
no MCP connector tools (direct or Gateway) are loaded or offered.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from ai_tools.base import ToolContext
from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator
from ee.falcon_ai.llm_client import FalconLLMClient

CONNECTOR_ID = "00000000-0000-4000-8000-000000000099"
ORG_ID = "00000000-0000-4000-8000-000000000010"
WS_ID = "00000000-0000-4000-8000-000000000020"


def _pass_model(turns):
    async def stream(client, messages, tools=None):
        turns.append((messages, tools))
        yield {
            "choices": [
                {
                    "delta": {
                        "content": '{"result": "Pass", "explanation": "Checked."}'
                    },
                    "finish_reason": "stop",
                }
            ]
        }

    return stream


def _connector_tool(name, connector_id, annotations):
    return SimpleNamespace(
        name=name,
        description=f"Connector tool {name}",
        input_schema={"type": "object"},
        category="mcp_external",
        annotations=annotations,
        _connector=SimpleNamespace(id=connector_id),
    )


@pytest.mark.parametrize(
    "context",
    [
        ToolContext.unauthenticated(),
        ToolContext(
            user=None,
            organization=SimpleNamespace(id=ORG_ID),
            workspace=SimpleNamespace(id=WS_ID),
        ),
        ToolContext(
            user=SimpleNamespace(id="user-1"),
            organization=SimpleNamespace(id=ORG_ID),
            workspace=None,
        ),
        ToolContext(
            user=SimpleNamespace(id="user-1"),
            organization=None,
            workspace=SimpleNamespace(id=WS_ID),
        ),
    ],
    ids=["unauthenticated", "missing_user", "missing_workspace", "missing_org"],
)
def test_connector_tools_do_not_load_without_resolved_caller_scope(context):
    turns = []
    evaluator = AgentEvaluator(
        rule_prompt="Judge the answer.",
        model="turing_large",
        output_type="Pass/Fail",
        agent_mode="auto",
        organization_id=ORG_ID,
        workspace_id=WS_ID,
        tools={"connectors": [CONNECTOR_ID]},
    )
    read_only = _connector_tool("mcp_read_item", CONNECTOR_ID, {"readOnlyHint": True})
    with (
        patch.object(FalconLLMClient, "stream_completion", _pass_model(turns)),
        patch.object(evaluator, "_build_tool_context", return_value=context),
        patch.object(
            evaluator,
            "_build_llm_override",
            return_value={"provider": "openai", "model": "test-model"},
        ),
        patch.object(evaluator, "_build_bound_kb_tool", return_value=(None, [])),
        patch(
            "ee.falcon_ai.mcp_tools.load_mcp_tools", return_value=[read_only]
        ) as mock_load_mcp,
        patch(
            "ee.falcon_ai.mcp_tools.load_gateway_mcp_tools", return_value=[read_only]
        ) as mock_load_gw,
    ):
        result = evaluator.run()

    assert result.eval_results[0]["data"]["result"] == "Pass"
    mock_load_mcp.assert_not_called()
    mock_load_gw.assert_not_called()
    (_, tools) = turns[0]
    assert not tools


def test_connector_tools_pass_resolved_caller_to_both_mcp_loaders():
    fake_org = SimpleNamespace(id=ORG_ID)
    fake_ws = SimpleNamespace(id=WS_ID)
    fake_user = SimpleNamespace(id="user-1")
    context = ToolContext(user=fake_user, organization=fake_org, workspace=fake_ws)
    turns = []
    evaluator = AgentEvaluator(
        rule_prompt="Judge the answer.",
        model="turing_large",
        output_type="Pass/Fail",
        agent_mode="auto",
        organization_id=ORG_ID,
        workspace_id=WS_ID,
        tools={"connectors": [CONNECTOR_ID]},
    )
    direct_ro = _connector_tool("mcp_direct_get", CONNECTOR_ID, {"readOnlyHint": True})
    gateway_ro = _connector_tool(
        "mcp_gateway_get", CONNECTOR_ID, {"readOnlyHint": True}
    )
    gateway_write = _connector_tool(
        "mcp_gateway_create", CONNECTOR_ID, {"readOnlyHint": False}
    )

    with (
        patch.object(FalconLLMClient, "stream_completion", _pass_model(turns)),
        patch.object(evaluator, "_build_tool_context", return_value=context),
        patch.object(
            evaluator,
            "_build_llm_override",
            return_value={"provider": "openai", "model": "test-model"},
        ),
        patch.object(evaluator, "_build_bound_kb_tool", return_value=(None, [])),
        patch(
            "ee.falcon_ai.mcp_tools.load_mcp_tools", return_value=[direct_ro]
        ) as mock_load_mcp,
        patch(
            "ee.falcon_ai.mcp_tools.load_gateway_mcp_tools",
            return_value=[gateway_ro, gateway_write],
        ) as mock_load_gw,
    ):
        result = evaluator.run()

    assert result.eval_results[0]["data"]["result"] == "Pass"
    mock_load_mcp.assert_called_once_with(
        organization=fake_org, workspace=fake_ws, user=fake_user
    )
    mock_load_gw.assert_called_once_with(
        organization=fake_org, workspace=fake_ws, user=fake_user, shared_run=True
    )
    (_, tools) = turns[0]
    offered = {tool["function"]["name"] for tool in tools or []}
    assert offered == {"mcp_direct_get", "mcp_gateway_get"}


@pytest.mark.django_db
@pytest.mark.parametrize("case", ["no_user", "inactive", "outsider", "no_workspace"])
def test_build_tool_context_blocks_connector_loading_for_unauthorized_callers(
    organization, user, workspace, case
):
    import uuid

    from accounts.models.organization import Organization
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import Workspace
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    actor_id = None
    target_ws = workspace
    suffix = uuid.uuid4().hex[:8]

    if case == "inactive":
        inactive = User.objects.create_user(
            email=f"inactive-eval-{suffix}@example.test",
            password="test-password-123",
            name="Inactive Member",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
            config={},
        )
        OrganizationMembership.no_workspace_objects.update_or_create(
            user=inactive,
            organization=organization,
            defaults={
                "role": OrganizationRoles.MEMBER,
                "level": Level.MEMBER,
                "is_active": True,
            },
        )
        inactive.is_active = False
        inactive.save(update_fields=["is_active"])
        actor_id = str(inactive.id)
    elif case == "outsider":
        other_org = Organization.objects.create(name=f"Other Org {suffix}")
        outsider = User.objects.create_user(
            email=f"outsider-eval-{suffix}@example.test",
            password="test-password-123",
            name="Outsider",
            organization=other_org,
            organization_role=OrganizationRoles.OWNER,
            config={},
        )
        OrganizationMembership.no_workspace_objects.update_or_create(
            user=outsider,
            organization=other_org,
            defaults={
                "role": OrganizationRoles.OWNER,
                "level": Level.OWNER,
                "is_active": True,
            },
        )
        actor_id = str(outsider.id)
    elif case == "no_workspace":
        restricted = Workspace.objects.create(
            name=f"Restricted eval workspace {suffix}",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        member = User.objects.create_user(
            email=f"other-ws-member-{suffix}@example.test",
            password="test-password-123",
            name="Other WS Member",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
            config={},
        )
        OrganizationMembership.no_workspace_objects.update_or_create(
            user=member,
            organization=organization,
            defaults={
                "role": OrganizationRoles.MEMBER,
                "level": Level.MEMBER,
                "is_active": True,
            },
        )
        actor_id = str(member.id)
        target_ws = restricted

    evaluator = AgentEvaluator(
        rule_prompt="Judge the answer.",
        model="turing_large",
        output_type="Pass/Fail",
        agent_mode="auto",
        organization_id=str(organization.id),
        workspace_id=str(target_ws.id),
        user_id=actor_id,
        tools={"connectors": [CONNECTOR_ID]},
    )
    turns = []
    with (
        patch.object(FalconLLMClient, "stream_completion", _pass_model(turns)),
        patch.object(
            evaluator,
            "_build_llm_override",
            return_value={"provider": "openai", "model": "test-model"},
        ),
        patch.object(evaluator, "_build_bound_kb_tool", return_value=(None, [])),
        patch("ee.falcon_ai.mcp_tools.load_mcp_tools") as mock_load_mcp,
        patch("ee.falcon_ai.mcp_tools.load_gateway_mcp_tools") as mock_load_gw,
    ):
        result = evaluator.run()

    assert result.eval_results[0]["data"]["result"] == "Pass"
    mock_load_mcp.assert_not_called()
    mock_load_gw.assert_not_called()
    (_, tools) = turns[0]
    assert not tools
