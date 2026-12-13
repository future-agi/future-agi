"""An agent eval built by the engine loads connector tools as its acting user.

``create_eval_instance(..., actor_user_id=...)`` names the user the run acts
as. A user id stored in the configuration does not count. The evaluator then
loads only the tools of the eval's connectors that this user may run: both
tools for a member with write access, only the read-only one for a viewer, and
none without an acting user.

Each test builds a real ``AgentEvaluator`` from a saved template through
``create_eval_instance``, runs it with a stand-in model and reads the tools
offered to it. The tool context is built for real, not replaced. Permission
checks run against real organization, workspace and membership rows.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import override_settings

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from ai_tools.registry import registry
from evaluations.engine.instance import create_eval_instance
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = [pytest.mark.requires_ee, pytest.mark.django_db(transaction=True)]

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
# The names the model sees: mcp_<connector name>_<tool name>.
A_READ = "mcp_records_a_lookup_record"
A_WRITE = "mcp_records_a_update_record"


def _org_user(organization, label, role, level):
    """A user with an active membership of ``organization`` and no workspace."""
    user = User.objects.create_user(
        email=f"agent-actor-{label}-{uuid.uuid4().hex[:8]}@example.test",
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


@pytest.fixture
def scope():
    """Workspace A with a writer, a viewer, a connector and an agent template.

    The connector has a read-only tool and a write tool. The template, saved
    in workspace A, names the connector in its tools configuration.
    """
    from ee.falcon_ai.models import MCPConnector

    clear_workspace_context()
    org = Organization.objects.create(name="Agent eval actor scope")
    owner, _ = _org_user(org, "owner", OrganizationRoles.OWNER, Level.OWNER)
    writer, writer_org = _org_user(
        org, "writer", OrganizationRoles.MEMBER, Level.MEMBER
    )
    viewer, viewer_org = _org_user(
        org, "viewer", OrganizationRoles.MEMBER, Level.MEMBER
    )
    Workspace.objects.create(
        name="Default", organization=org, created_by=owner, is_default=True
    )
    ws_a = Workspace.objects.create(
        name="Workspace A", organization=org, created_by=owner
    )
    _grant(
        writer,
        writer_org,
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
    connector = MCPConnector.no_workspace_objects.create(
        organization=org,
        workspace=ws_a,
        name="Records A",
        server_url="http://127.0.0.1:9/mcp",
        auth_type="none",
        is_active=True,
        is_verified=True,
        discovered_tools=[READ_TOOL, WRITE_TOOL],
    )
    template = EvalTemplate.objects.create(
        name=f"agent-actor-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=ws_a,
        owner=OwnerChoices.USER.value,
        eval_type="agent",
        config={
            "eval_type_id": "AgentEvaluator",
            "rule_prompt": "Check that the answer is polite.",
            "output": "Pass/Fail",
            "required_keys": [],
            "model": "turing_large",
            "agent_mode": "auto",
            "tools": {"connectors": [str(connector.pk)]},
        },
    )

    # Preconditions: the roles and the template are what each test relies on.
    assert writer.can_write_to_workspace(ws_a)
    assert viewer.can_access_workspace(ws_a)
    assert not viewer.can_write_to_workspace(ws_a)
    assert template.organization_id == org.pk
    assert template.workspace_id == ws_a.pk

    clear_workspace_context()
    yield SimpleNamespace(
        org=org,
        ws_a=ws_a,
        writer=writer,
        viewer=viewer,
        connector=connector,
        template=template,
    )
    clear_workspace_context()


def _build(scope, *, stored_user=None, **actor):
    """Build the evaluator the way the engine's callers do.

    ``stored_user`` puts a user id into the configuration, as a binding could.
    ``actor`` is ``actor_user_id=...``, or nothing for a caller that has none.
    """
    from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator

    config = {"user_id": str(stored_user.pk)} if stored_user is not None else {}
    with override_settings(EVAL_BUILD_FROM_VERSION_ENABLED=0):
        evaluator, _ = create_eval_instance(
            AgentEvaluator,
            scope.template,
            config=config,
            organization_id=str(scope.org.pk),
            workspace_id=str(scope.ws_a.pk),
            **actor,
        )

    assert isinstance(evaluator, AgentEvaluator)
    # Control: the template's connector and workspace A reach the evaluator.
    assert evaluator.tools_config == {"connectors": [str(scope.connector.pk)]}
    assert evaluator.organization_id == str(scope.org.pk)
    assert evaluator.workspace_id == str(scope.ws_a.pk)
    return evaluator


def _offered_tools(evaluator):
    """Run the eval with a stand-in model; return the tool names it was offered."""
    from ee.falcon_ai.llm_client import FalconLLMClient

    offered = []

    async def model(client, messages, tools=None):
        offered.append({tool["function"]["name"] for tool in tools or []})
        verdict = '{"result": "Pass", "explanation": "The answer is polite."}'
        yield {"choices": [{"delta": {"content": verdict}, "finish_reason": "stop"}]}

    with (
        patch.object(FalconLLMClient, "stream_completion", model),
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


def test_actor_with_write_access_gets_both_tools(scope):
    evaluator = _build(scope, actor_user_id=str(scope.writer.pk))

    assert evaluator.user_id == str(scope.writer.pk)
    assert _offered_tools(evaluator) == {A_READ, A_WRITE}


def test_viewer_actor_gets_only_the_read_only_tool(scope):
    evaluator = _build(scope, actor_user_id=str(scope.viewer.pk))

    assert evaluator.user_id == str(scope.viewer.pk)
    assert _offered_tools(evaluator) == {A_READ}


def test_stored_user_id_does_not_replace_the_viewer_actor(scope):
    """The configuration names the writer; the run acts as the viewer."""
    evaluator = _build(
        scope, stored_user=scope.writer, actor_user_id=str(scope.viewer.pk)
    )

    assert evaluator.user_id == str(scope.viewer.pk)
    assert _offered_tools(evaluator) == {A_READ}


@pytest.mark.parametrize("actor", ["omitted", "none"])
def test_no_actor_gets_no_connector_tools_even_with_a_stored_user_id(scope, actor):
    """The configuration names the writer; the caller names nobody."""
    caller = {"actor_user_id": None} if actor == "none" else {}
    evaluator = _build(scope, stored_user=scope.writer, **caller)

    assert evaluator.user_id is None
    assert _offered_tools(evaluator) == set()
