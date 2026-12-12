"""An agent evaluation loads connector tools only as the member its user_id names.

Only connectors that the eval's tools config names, and that the member may
use in the eval's workspace, give tools. A member who cannot write to that
workspace (a workspace viewer) gets only tools annotated read-only. Without a
user_id no connector tool loads, even though the tool context would fall back
to another user of the organization.

Each test constructs ``AgentEvaluator`` with ``user_id`` directly, runs a real
evaluation through ``AgentEvaluator.run`` with a stand-in model and reads the
tools offered to it. Permission checks run against real organization,
workspace and membership rows.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from ai_tools.base import ToolContext
from ai_tools.registry import registry
from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator
from ee.falcon_ai.llm_client import FalconLLMClient
from ee.falcon_ai.models import MCPConnector
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db(transaction=True)

READ_TOOL = {
    "name": "lookup_record",
    "description": "Read one record",
    "inputSchema": {"type": "object", "properties": {}},
    "annotations": {"readOnlyHint": True},
}
WRITE_TOOL = {
    "name": "update_record",
    "description": "Change one record",
    "inputSchema": {"type": "object", "properties": {}},
}
OTHER_WORKSPACE_TOOL = {
    "name": "lookup_other_record",
    "description": "Read one record of the other workspace",
    "inputSchema": {"type": "object", "properties": {}},
    "annotations": {"readOnlyHint": True},
}
# The names the model sees: mcp_<connector name>_<tool name>.
A_READ = "mcp_records_a_lookup_record"
A_WRITE = "mcp_records_a_update_record"
B_READ = "mcp_records_b_lookup_other_record"


def _org_user(organization, label, role, level):
    """A user with an active membership of ``organization`` and no workspace."""
    user = User.objects.create_user(
        email=f"agent-eval-{label}-{uuid.uuid4().hex[:8]}@example.test",
        password="test-password",
        name=label,
        organization=organization,
        organization_role=role,
        config={},
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={"role": role, "level": level, "is_active": True},
    )
    return user, membership


def _grant(user, org_membership, workspace, role, level):
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=user,
        workspace=workspace,
        defaults={
            "organization_membership": org_membership,
            "role": role,
            "level": level,
            "is_active": True,
        },
    )


def _connector(organization, workspace, name, tools):
    return MCPConnector.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        name=name,
        server_url="http://127.0.0.1:9/mcp",
        auth_type="none",
        is_active=True,
        is_verified=True,
        discovered_tools=tools,
    )


@pytest.fixture
def scope():
    """Workspaces A and B of one organization, with a connector in each.

    In A: a member with write access and a viewer. In B: one member.
    """
    clear_workspace_context()
    org = Organization.objects.create(name="Agent eval connector scope")
    owner, _ = _org_user(org, "owner", OrganizationRoles.OWNER, Level.OWNER)
    member, member_org = _org_user(
        org, "member", OrganizationRoles.MEMBER, Level.MEMBER
    )
    viewer, viewer_org = _org_user(
        org, "viewer", OrganizationRoles.MEMBER, Level.MEMBER
    )
    b_member, b_member_org = _org_user(
        org, "b-member", OrganizationRoles.MEMBER, Level.MEMBER
    )
    Workspace.objects.create(
        name="Default", organization=org, created_by=owner, is_default=True
    )
    ws_a = Workspace.objects.create(
        name="Workspace A", organization=org, created_by=owner
    )
    ws_b = Workspace.objects.create(
        name="Workspace B", organization=org, created_by=owner
    )
    _grant(
        member,
        member_org,
        ws_a,
        OrganizationRoles.WORKSPACE_MEMBER,
        Level.WORKSPACE_MEMBER,
    )
    _grant(
        viewer,
        viewer_org,
        ws_a,
        OrganizationRoles.WORKSPACE_VIEWER,
        Level.WORKSPACE_VIEWER,
    )
    _grant(
        b_member,
        b_member_org,
        ws_b,
        OrganizationRoles.WORKSPACE_MEMBER,
        Level.WORKSPACE_MEMBER,
    )
    connector_a = _connector(org, ws_a, "Records A", [READ_TOOL, WRITE_TOOL])
    connector_b = _connector(org, ws_b, "Records B", [OTHER_WORKSPACE_TOOL])

    # Preconditions: the roles are what each test relies on.
    assert member.can_write_to_workspace(ws_a)
    assert viewer.can_access_workspace(ws_a)
    assert not viewer.can_write_to_workspace(ws_a)
    assert not member.can_access_workspace(ws_b)
    assert b_member.can_write_to_workspace(ws_b)
    assert not b_member.can_access_workspace(ws_a)

    clear_workspace_context()
    yield SimpleNamespace(
        org=org,
        ws_a=ws_a,
        member=member,
        viewer=viewer,
        b_member=b_member,
        connector_a=connector_a,
        connector_b=connector_b,
    )
    clear_workspace_context()


@pytest.fixture
def outsider(scope):
    """A user with write access in another organization, and none in this one."""
    other_org = Organization.objects.create(name="Another organization")
    user, _ = _org_user(other_org, "outsider", OrganizationRoles.OWNER, Level.OWNER)
    workspace = Workspace.objects.create(
        name="Outside", organization=other_org, created_by=user, is_default=True
    )
    # Preconditions: write access at home, no access to the scope's org.
    assert user.can_write_to_workspace(workspace)
    assert not user.can_access_organization(scope.org)
    assert not user.can_access_workspace(scope.ws_a)
    clear_workspace_context()
    return user


def _evaluator(scope, user, connectors):
    """An agent eval of workspace A whose tools config names ``connectors``."""
    return AgentEvaluator(
        rule_prompt="Check that the answer is polite.",
        model="turing_large",
        output_type="Pass/Fail",
        agent_mode="auto",
        tools={"connectors": [str(connector.pk) for connector in connectors]},
        organization_id=str(scope.org.pk),
        workspace_id=str(scope.ws_a.pk),
        user_id=str(user.pk) if user is not None else None,
    )


def _offered_tools(evaluator):
    """Run the eval with a stand-in model; return the tool names it was offered."""
    offered = []

    async def model(client, messages, tools=None):
        offered.append({tool["function"]["name"] for tool in tools or []})
        verdict = '{"result": "Pass", "explanation": "The answer is polite."}'
        yield {"choices": [{"delta": {"content": verdict}, "finish_reason": "stop"}]}

    empty = ToolContext(user=None, organization=None, workspace=None)
    with (
        patch.object(FalconLLMClient, "stream_completion", model),
        patch.object(evaluator, "_build_tool_context", return_value=empty),
        patch.object(
            evaluator,
            "_build_llm_override",
            return_value={"provider": "openai", "model": "test-model"},
        ),
        patch.object(registry, "get", side_effect={}.get),
    ):
        result = evaluator.run()

    assert result.eval_results[0]["data"]["result"] == "Pass"
    return offered[0]


def test_viewer_is_offered_only_the_read_only_tool(scope):
    evaluator = _evaluator(scope, scope.viewer, [scope.connector_a])

    assert _offered_tools(evaluator) == {A_READ}
    # The tools of this run execute as the same viewer.
    assert evaluator._build_tool_context().user == scope.viewer


def test_member_with_write_access_is_offered_both_tools(scope):
    evaluator = _evaluator(scope, scope.member, [scope.connector_a])

    assert _offered_tools(evaluator) == {A_READ, A_WRITE}


def test_run_without_a_member_loads_no_connector_tools(scope):
    evaluator = _evaluator(scope, None, [scope.connector_a])
    # Precondition: the tool context falls back to another user of the
    # organization, so connector tools must not depend on it.
    assert evaluator._build_tool_context().user is not None

    assert _offered_tools(evaluator) == set()


def test_inactive_member_loads_no_connector_tools(scope):
    User.objects.filter(pk=scope.member.pk).update(is_active=False)
    evaluator = _evaluator(scope, scope.member, [scope.connector_a])

    assert _offered_tools(evaluator) == set()


def test_member_of_another_organization_loads_no_connector_tools(scope, outsider):
    """The eval of workspace A names a member of another organization."""
    evaluator = _evaluator(scope, outsider, [scope.connector_a])

    assert evaluator._load_connector_tools([str(scope.connector_a.pk)]) == []
    assert _offered_tools(evaluator) == set()


def test_member_without_access_to_the_eval_workspace_loads_none(scope):
    """The running member belongs to workspace B; the eval is of workspace A."""
    evaluator = _evaluator(
        scope, scope.b_member, [scope.connector_a, scope.connector_b]
    )

    assert _offered_tools(evaluator) == set()


def test_connector_of_another_workspace_is_not_loaded(scope):
    """Control: the tools config names workspace B's connector too; only A's
    load. The connector query was already limited to the eval's workspace, so
    this passes without the member check; the test above is the one that
    fails without it."""
    evaluator = _evaluator(scope, scope.member, [scope.connector_a, scope.connector_b])

    offered = _offered_tools(evaluator)

    assert B_READ not in offered
    assert offered == {A_READ, A_WRITE}
