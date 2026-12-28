"""The eval orchestrator lists and calls only the MCP tools the caller's role allows.

A caller who cannot write to the workspace (a workspace viewer) gets only tools
whose MCP annotations mark them read-only: when tools are listed, when one is
called, and again just before the request is sent.

Permission checks run against real organization, workspace and membership rows.
Only the outbound MCP request is replaced.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from ee.agenthub.eval_orchestrator.orchestrator import EvalOrchestrator
from ee.agenthub.eval_orchestrator.utils import gather_available_resources
from ee.falcon_ai.mcp_proxy import AttemptRefused
from ee.falcon_ai.mcp_tools import _is_read_only_tool
from ee.falcon_ai.models import MCPConnector
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    workspace_context,
)

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.requires_ee]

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
READ, WRITE = READ_TOOL["name"], WRITE_TOOL["name"]


def _org_user(organization, label, role, level):
    user = User.objects.create_user(
        email=f"orchestrator-{label}-{uuid.uuid4().hex[:8]}@example.test",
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


def _seat(user, membership, workspace, role, level):
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=user,
        workspace=workspace,
        defaults={
            "organization_membership": membership,
            "role": role,
            "level": level,
            "is_active": True,
        },
    )


@pytest.fixture
def scope():
    """One workspace with a member who can write, a viewer and a connector."""
    clear_workspace_context()
    org = Organization.objects.create(name="Orchestrator MCP caller role")
    owner, _ = _org_user(org, "owner", OrganizationRoles.OWNER, Level.OWNER)
    member, member_org = _org_user(
        org, "member", OrganizationRoles.MEMBER, Level.MEMBER
    )
    viewer, viewer_org = _org_user(
        org, "viewer", OrganizationRoles.MEMBER, Level.MEMBER
    )
    Workspace.objects.create(
        name="Default", organization=org, created_by=owner, is_default=True
    )
    workspace = Workspace.objects.create(
        name="Workspace A", organization=org, created_by=owner
    )
    _seat(
        member,
        member_org,
        workspace,
        OrganizationRoles.WORKSPACE_MEMBER,
        Level.WORKSPACE_MEMBER,
    )
    _seat(
        viewer,
        viewer_org,
        workspace,
        OrganizationRoles.WORKSPACE_VIEWER,
        Level.WORKSPACE_VIEWER,
    )
    connector = MCPConnector.no_workspace_objects.create(
        organization=org,
        workspace=workspace,
        name="Records",
        server_url="http://127.0.0.1:9/mcp",
        auth_type="none",
        is_active=True,
        is_verified=True,
        discovered_tools=[READ_TOOL, WRITE_TOOL],
    )
    assert member.can_write_to_workspace(workspace)
    assert viewer.can_access_workspace(workspace)
    assert not viewer.can_write_to_workspace(workspace)
    clear_workspace_context()
    yield SimpleNamespace(
        org=org,
        workspace=workspace,
        member=member,
        member_org=member_org,
        viewer=viewer,
        connector=connector,
    )
    clear_workspace_context()


@pytest.fixture
def outbound():
    """Replace only the outbound request. Like a real attempt, the stand-in runs
    ``on_attempt``, then the caller's ``before_send`` check, and records the
    request only when that check passes."""
    state = SimpleNamespace(sent=[], on_attempt=None)

    def execute_tool_sync(connector, tool_name, params, before_send=None):
        if state.on_attempt is not None:
            state.on_attempt()
        try:
            if before_send is not None:
                before_send()
        except AttemptRefused as refused:
            return {"content": str(refused), "is_error": True}
        state.sent.append(tool_name)
        return {"content": f"ok:{tool_name}", "is_error": False}

    with patch(
        "ee.falcon_ai.mcp_proxy.MCPConnectorProxy.execute_tool_sync",
        Mock(side_effect=execute_tool_sync),
    ):
        yield state


def _orchestrator(scope, **caller):
    """An orchestrator for the real tool dispatch. No model client is built."""
    instance = EvalOrchestrator.__new__(EvalOrchestrator)
    instance.eval_config = SimpleNamespace(
        organization_id=str(scope.org.pk),
        available_resources={"mcp_tools": [{"name": READ}, {"name": WRITE}]},
        **caller,
    )
    instance._resources_used = []
    return instance


def _listed(scope, user):
    resources = gather_available_resources(
        str(scope.org.pk), user=user, workspace=scope.workspace
    )
    return [tool["name"] for tool in resources["mcp_tools"]]


def test_viewer_is_listed_only_read_only_tools(scope):
    assert _listed(scope, scope.member) == [READ, WRITE]
    assert _listed(scope, scope.viewer) == [READ]


def test_viewer_may_call_only_read_only_tools(scope, outbound):
    orchestrator = _orchestrator(scope, user=scope.viewer, workspace=scope.workspace)

    refused = orchestrator._tool_call_mcp(WRITE, {})

    assert refused["result"]["is_error"] is True
    assert outbound.sent == []
    assert orchestrator._resources_used == []

    allowed = orchestrator._tool_call_mcp(READ, {})

    assert allowed["result"]["is_error"] is False
    assert outbound.sent == [READ]


def test_member_with_write_access_may_call_write_tools(scope, outbound):
    orchestrator = _orchestrator(scope, user=scope.member, workspace=scope.workspace)

    result = orchestrator._tool_call_mcp(WRITE, {})

    assert result["result"]["is_error"] is False
    assert outbound.sent == [WRITE]


def _lower_role(scope):
    _seat(
        scope.member,
        scope.member_org,
        scope.workspace,
        OrganizationRoles.WORKSPACE_VIEWER,
        Level.WORKSPACE_VIEWER,
    )


def test_role_lowered_before_send_refuses_the_write_call(scope, outbound):
    orchestrator = _orchestrator(scope, user=scope.member, workspace=scope.workspace)
    outbound.on_attempt = lambda: _lower_role(scope)

    result = orchestrator._tool_call_mcp(WRITE, {})

    assert result["result"]["is_error"] is True
    assert outbound.sent == []


def test_request_caller_follows_the_same_role_rule(scope, outbound):
    """Without a caller on the config, the caller bound to the request is used."""
    with workspace_context(scope.workspace, scope.org, scope.viewer):
        refused = _orchestrator(scope)._tool_call_mcp(WRITE, {})
        allowed = _orchestrator(scope)._tool_call_mcp(READ, {})

    assert "error" in refused
    assert allowed["result"]["is_error"] is False
    assert outbound.sent == [READ]

    outbound.on_attempt = lambda: _lower_role(scope)
    with workspace_context(scope.workspace, scope.org, scope.member):
        lowered = _orchestrator(scope)._tool_call_mcp(WRITE, {})

    assert lowered.get("error") or lowered["result"]["is_error"] is True
    assert outbound.sent == [READ]


@pytest.mark.parametrize(
    "annotations, read_only",
    [
        ({"readOnlyHint": True}, True),
        ({"readOnlyHint": True, "destructiveHint": False}, True),
        ({"readOnlyHint": True, "destructiveHint": True}, False),
        ({"readOnlyHint": "true"}, False),
        ({}, False),
        (None, False),
    ],
)
def test_only_an_explicit_read_only_hint_marks_a_tool_read_only(annotations, read_only):
    assert _is_read_only_tool({"name": "t", "annotations": annotations}) is read_only
