"""The eval orchestrator lists and calls only the MCP tools its caller may use.

Only connectors in the caller's own workspace are listed or called. A caller
who cannot write to that workspace (a workspace viewer) gets only tools whose
MCP annotations mark them read-only: when tools are listed, when one is
called, and again just before the request is sent.

Permission checks run against real organization, workspace and membership
rows. Only the outbound MCP request is replaced.
"""

import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from ai_tools.base import ToolContext
from ai_tools.tools.evaluations.evaluate_with_agent import EvaluateWithAgentTool
from ee.agenthub.eval_orchestrator.orchestrator import EvalConfig, EvalOrchestrator
from ee.agenthub.eval_orchestrator.utils import gather_available_resources
from ee.falcon_ai.mcp_proxy import AttemptRefused
from ee.falcon_ai.models import MCPConnector
from ee.falcon_ai.tool_scope import accessible_connectors
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    get_current_user,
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
OTHER_WORKSPACE_TOOL = {
    "name": "lookup_other_record",
    "description": "Read one record of the other workspace",
    "inputSchema": {"type": "object", "properties": {}},
    "annotations": {"readOnlyHint": True},
}
UNAVAILABLE = {"error": "Connector is not available in this workspace."}
OTHER_TOOL_NOT_FOUND = {
    "error": f"No connector found with tool '{OTHER_WORKSPACE_TOOL['name']}'"
}


def _org_user(organization, label, role, level):
    """A user with an active membership of ``organization`` and no workspace."""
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
    org = Organization.objects.create(name="Orchestrator MCP caller scope")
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
    assert not viewer.can_access_workspace(ws_b)
    assert b_member.can_write_to_workspace(ws_b)
    assert not b_member.can_access_workspace(ws_a)

    clear_workspace_context()
    yield SimpleNamespace(
        org=org,
        ws_a=ws_a,
        ws_b=ws_b,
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
    return SimpleNamespace(org=other_org, user=user, workspace=workspace)


@pytest.fixture
def outbound():
    """Replace only the outbound MCP request. Authorization runs for real.

    Like a real attempt, the stand-in runs ``on_attempt`` (when set), then
    the caller's ``before_send`` check, and records the request only if that
    check passes. A refusal comes back as an error result, as the real
    ``MCPConnectorProxy.execute_tool_sync`` returns it.
    """
    state = SimpleNamespace(sent=[], on_attempt=None)

    def execute_tool_sync(connector, tool_name, params, before_send=None):
        if state.on_attempt is not None:
            state.on_attempt()
        try:
            if before_send is not None:
                before_send()
        except AttemptRefused as refused:
            return {"content": str(refused), "is_error": True}
        state.sent.append((connector.pk, tool_name))
        return {"content": f"ok:{tool_name}", "is_error": False}

    with patch(
        "ee.falcon_ai.mcp_proxy.MCPConnectorProxy.execute_tool_sync",
        Mock(side_effect=execute_tool_sync),
    ) as mock:
        state.mock = mock
        yield state


def _context(user, scope, workspace):
    return ToolContext(
        user=user, organization=scope.org, workspace=workspace, support_session=False
    )


def _listing(connector, *schemas):
    """Listing entries in the form the gatherer records them."""
    return [
        {
            "name": schema["name"],
            "description": schema["description"],
            "connector_id": str(connector.pk),
        }
        for schema in schemas
    ]


def _orchestrator(scope, mcp_tools, caller_context=None):
    """An orchestrator for the real tool dispatch. No model client is built."""
    instance = EvalOrchestrator.__new__(EvalOrchestrator)
    instance.eval_config = SimpleNamespace(
        organization_id=str(scope.org.pk),
        available_resources={"mcp_tools": mcp_tools},
        caller_context=caller_context,
    )
    instance._resources_used = []
    return instance


def _call(orchestrator, tool_name):
    return orchestrator._execute_tool(
        "call_mcp_tool", {"tool_name": tool_name, "params": {}}
    )


def _ok(tool_name):
    return {
        "tool_name": tool_name,
        "result": {"content": f"ok:{tool_name}", "is_error": False},
    }


# ---------------------------------------------------------------------------
# Listing
# ---------------------------------------------------------------------------


def test_listing_has_only_the_callers_workspace_and_allowed_tools(scope):
    org_id = str(scope.org.pk)

    member = gather_available_resources(
        org_id, context=_context(scope.member, scope, scope.ws_a)
    )
    viewer = gather_available_resources(
        org_id, context=_context(scope.viewer, scope, scope.ws_a)
    )
    b_member = gather_available_resources(
        org_id, context=_context(scope.b_member, scope, scope.ws_b)
    )

    # Workspace B's connector is not listed in workspace A.
    assert member["mcp_tools"] == _listing(scope.connector_a, READ_TOOL, WRITE_TOOL)
    # A viewer is listed only the tool annotated read-only.
    assert viewer["mcp_tools"] == _listing(scope.connector_a, READ_TOOL)
    # Control: workspace B's own member is listed B's connector.
    assert b_member["mcp_tools"] == _listing(scope.connector_b, OTHER_WORKSPACE_TOOL)


def test_listing_without_a_complete_caller_has_no_mcp_tools(scope):
    org_id = str(scope.org.pk)
    member_a = _context(scope.member, scope, scope.ws_a)

    # The caller bound to the request does not stand in for a missing one.
    with workspace_context(scope.ws_a, scope.org, scope.member):
        assert gather_available_resources(org_id)["mcp_tools"] == []
        assert gather_available_resources(org_id, context=None)["mcp_tools"] == []

    incomplete = [
        _context(None, scope, scope.ws_a),
        _context(scope.member, scope, None),
        ToolContext(
            user=scope.member,
            organization=None,
            workspace=scope.ws_a,
            support_session=False,
        ),
    ]
    for context in incomplete:
        resources = gather_available_resources(org_id, context=context)
        assert resources["mcp_tools"] == []
    # The caller belongs to another organization than the one asked for.
    other_org = gather_available_resources(str(uuid.uuid4()), context=member_a)
    assert other_org["mcp_tools"] == []
    # Control: the same complete caller is listed tools.
    assert gather_available_resources(org_id, context=member_a)["mcp_tools"]


# ---------------------------------------------------------------------------
# Calls to a tool of another workspace
# ---------------------------------------------------------------------------


def _assert_not_sent(orchestrator, outbound):
    assert outbound.mock.call_count == 0
    assert outbound.sent == []
    assert orchestrator._resources_used == []


def test_other_workspace_tool_is_refused_with_no_caller_anywhere(scope, outbound):
    """No user on the config and none bound to the request."""
    assert get_current_user() is None
    orchestrator = _orchestrator(scope, [{"name": OTHER_WORKSPACE_TOOL["name"]}])

    result = _call(orchestrator, OTHER_WORKSPACE_TOOL["name"])

    assert result == UNAVAILABLE
    _assert_not_sent(orchestrator, outbound)


def test_other_workspace_tool_is_refused_for_the_config_caller(scope, outbound):
    """The config's caller is a workspace A member; no request caller is bound."""
    assert get_current_user() is None
    orchestrator = _orchestrator(
        scope,
        _listing(scope.connector_b, OTHER_WORKSPACE_TOOL),
        caller_context=_context(scope.member, scope, scope.ws_a),
    )

    result = _call(orchestrator, OTHER_WORKSPACE_TOOL["name"])

    assert result == OTHER_TOOL_NOT_FOUND
    _assert_not_sent(orchestrator, outbound)


def test_config_caller_is_used_over_the_request_caller(scope, outbound):
    """The request is bound to a workspace B member, the config's caller is in A."""
    orchestrator = _orchestrator(
        scope,
        _listing(scope.connector_b, OTHER_WORKSPACE_TOOL),
        caller_context=_context(scope.member, scope, scope.ws_a),
    )

    with workspace_context(scope.ws_b, scope.org, scope.b_member):
        result = _call(orchestrator, OTHER_WORKSPACE_TOOL["name"])

    assert result == OTHER_TOOL_NOT_FOUND
    _assert_not_sent(orchestrator, outbound)


def test_other_workspace_tool_is_refused_for_the_request_caller(scope, outbound):
    """Control: a workspace A member bound to the request, nothing on the config."""
    orchestrator = _orchestrator(
        scope, _listing(scope.connector_b, OTHER_WORKSPACE_TOOL)
    )

    with workspace_context(scope.ws_a, scope.org, scope.member):
        result = _call(orchestrator, OTHER_WORKSPACE_TOOL["name"])

    assert result == OTHER_TOOL_NOT_FOUND
    _assert_not_sent(orchestrator, outbound)


# ---------------------------------------------------------------------------
# A member of another organization
# ---------------------------------------------------------------------------

OUTSIDER_CLAIMS = ["own-organization", "this-organization"]


def _outsider_context(scope, outsider, claim):
    """The outsider in their own workspace, or claiming workspace A."""
    if claim == "own-organization":
        organization, workspace = outsider.org, outsider.workspace
    else:
        organization, workspace = scope.org, scope.ws_a
    return ToolContext(
        user=outsider.user,
        organization=organization,
        workspace=workspace,
        support_session=False,
    )


@pytest.mark.parametrize("claim", OUTSIDER_CLAIMS)
def test_member_of_another_organization_is_listed_no_tools(scope, outsider, claim):
    context = _outsider_context(scope, outsider, claim)

    resources = gather_available_resources(str(scope.org.pk), context=context)

    assert resources["mcp_tools"] == []
    # Control: a member of workspace A is listed its tools.
    member = _context(scope.member, scope, scope.ws_a)
    assert gather_available_resources(str(scope.org.pk), context=member)["mcp_tools"]


@pytest.mark.parametrize(
    ("claim", "refusal"),
    [
        ("own-organization", UNAVAILABLE),
        (
            "this-organization",
            {"error": f"No connector found with tool '{READ_TOOL['name']}'"},
        ),
    ],
)
def test_member_of_another_organization_cannot_call_a_tool(
    scope, outsider, outbound, claim, refusal
):
    """The tool is workspace A's read-only one, so the refusal is not the role.
    The config carries the outsider; no caller is bound to the request."""
    assert get_current_user() is None
    orchestrator = _orchestrator(
        scope,
        _listing(scope.connector_a, READ_TOOL),
        caller_context=_outsider_context(scope, outsider, claim),
    )

    result = _call(orchestrator, READ_TOOL["name"])

    assert result == refusal
    _assert_not_sent(orchestrator, outbound)


# ---------------------------------------------------------------------------
# Write tools need write access
# ---------------------------------------------------------------------------


def test_viewer_may_call_only_read_only_tools(scope, outbound):
    # A listing that names the write tool, as a member's listing would.
    listing = _listing(scope.connector_a, READ_TOOL, WRITE_TOOL)
    viewer = _orchestrator(
        scope, listing, caller_context=_context(scope.viewer, scope, scope.ws_a)
    )

    with workspace_context(scope.ws_a, scope.org, scope.viewer):
        refused = _call(viewer, WRITE_TOOL["name"])

    assert refused == UNAVAILABLE
    _assert_not_sent(viewer, outbound)

    with workspace_context(scope.ws_a, scope.org, scope.viewer):
        read = _call(viewer, READ_TOOL["name"])

    assert read == _ok(READ_TOOL["name"])
    assert outbound.sent == [(scope.connector_a.pk, READ_TOOL["name"])]


def test_member_with_write_access_may_call_write_tools(scope, outbound):
    """Positive control: a member with write access calls the write tool, so
    the refusals above come from the role check, not from the call failing."""
    listing = _listing(scope.connector_a, READ_TOOL, WRITE_TOOL)
    member = _orchestrator(
        scope, listing, caller_context=_context(scope.member, scope, scope.ws_a)
    )

    with workspace_context(scope.ws_a, scope.org, scope.member):
        result = _call(member, WRITE_TOOL["name"])

    assert result == _ok(WRITE_TOOL["name"])
    assert outbound.sent == [(scope.connector_a.pk, WRITE_TOOL["name"])]
    assert member._resources_used == ["mcp"]


def test_role_lowered_before_send_refuses_the_write_call(scope, outbound):
    listing = _listing(scope.connector_a, WRITE_TOOL)
    orchestrator = _orchestrator(
        scope, listing, caller_context=_context(scope.member, scope, scope.ws_a)
    )
    with workspace_context(scope.ws_a, scope.org, scope.member):
        assert _call(orchestrator, WRITE_TOOL["name"]) == _ok(WRITE_TOOL["name"])
    assert outbound.sent == [(scope.connector_a.pk, WRITE_TOOL["name"])]
    outbound.sent.clear()
    orchestrator._resources_used.clear()

    def lower_to_viewer():
        lowered = WorkspaceMembership.no_workspace_objects.filter(
            user=scope.member, workspace=scope.ws_a
        ).update(
            role=OrganizationRoles.WORKSPACE_VIEWER,
            level=Level.WORKSPACE_VIEWER,
        )
        assert lowered == 1

    # The connector is chosen and checked first. The role drops after that,
    # just before the request would go out.
    outbound.on_attempt = lower_to_viewer
    with workspace_context(scope.ws_a, scope.org, scope.member):
        result = _call(orchestrator, WRITE_TOOL["name"])

    refused = f"Tool '{WRITE_TOOL['name']}' is no longer available in this workspace."
    assert result == {
        "tool_name": WRITE_TOOL["name"],
        "result": {"content": refused, "is_error": True},
    }
    assert outbound.mock.call_count == 2
    assert outbound.sent == []
    # A refused call is not recorded as a resource the evaluation used.
    assert orchestrator._resources_used == []


def test_call_goes_to_the_connector_the_listing_gave(scope, outbound):
    """Two workspace A connectors have a tool of the same name: read-only on
    one, a write tool on the other. The viewer's call goes to the listed one,
    even though name-only resolution would find the other first."""
    read_only = dict(READ_TOOL, name="sync_record", description="Read sync state")
    writing = dict(WRITE_TOOL, name="sync_record", description="Write sync state")
    read_only_connector = _connector(scope.org, scope.ws_a, "Sync read", [read_only])
    write_connector = _connector(scope.org, scope.ws_a, "Sync write", [writing])
    MCPConnector.no_workspace_objects.filter(pk=write_connector.pk).update(
        created_at=read_only_connector.created_at + timedelta(minutes=1)
    )
    viewer_ctx = _context(scope.viewer, scope, scope.ws_a)
    first_with_name = next(
        connector
        for connector in accessible_connectors(viewer_ctx)
        if any(s.get("name") == "sync_record" for s in connector.discovered_tools)
    )
    assert first_with_name.pk == write_connector.pk
    orchestrator = _orchestrator(
        scope, _listing(read_only_connector, read_only), caller_context=viewer_ctx
    )

    with workspace_context(scope.ws_a, scope.org, scope.viewer):
        result = _call(orchestrator, "sync_record")

    assert result == _ok("sync_record")
    assert outbound.sent == [(read_only_connector.pk, "sync_record")]
    # The viewer's own listing names only the read-only connector for it.
    listed = gather_available_resources(str(scope.org.pk), context=viewer_ctx)
    sync_entries = [t for t in listed["mcp_tools"] if t["name"] == "sync_record"]
    assert sync_entries == _listing(read_only_connector, read_only)


def test_model_prompt_has_no_connector_ids(scope, outbound):
    """Connector ids stay in the config for dispatch, not in the model's prompt."""
    listing = _listing(scope.connector_a, READ_TOOL)
    orchestrator = _orchestrator(
        scope, listing, caller_context=_context(scope.member, scope, scope.ws_a)
    )
    orchestrator.eval_config.criteria = "Is the reply polite?"
    orchestrator.eval_config.input_scope = "span"
    orchestrator.eval_config.source_id = str(uuid.uuid4())
    orchestrator.eval_config.choices = ["Passed", "Failed"]
    orchestrator.scorer = False
    orchestrator.scout_brief = {"available_resources": {"mcp_tools": listing}}
    orchestrator.tools = []

    prompt = orchestrator._build_user_prompt()

    assert READ_TOOL["name"] in prompt
    assert READ_TOOL["description"] in prompt
    assert str(scope.connector_a.pk) not in prompt
    # The listing itself is unchanged, so dispatch still finds the connector.
    with workspace_context(scope.ws_a, scope.org, scope.member):
        assert _call(orchestrator, READ_TOOL["name"]) == _ok(READ_TOOL["name"])
    assert outbound.sent == [(scope.connector_a.pk, READ_TOOL["name"])]


# ---------------------------------------------------------------------------
# evaluate_with_agent passes its caller on
# ---------------------------------------------------------------------------


def test_evaluate_with_agent_passes_its_caller_to_listing_and_config(scope):
    context = _context(scope.member, scope, scope.ws_a)
    resources = {"knowledge_bases": [], "feedback_count": 0, "mcp_tools": []}
    output = {
        "result": {"result": "Passed", "confidence": 0.9, "explanation": "Polite"},
        "model_used": "flash",
        "eval_calls": 1,
        "resources_used": [],
        "orchestrator_turns": 1,
        "token_usage": {},
    }
    tool_module = "ai_tools.tools.evaluations.evaluate_with_agent"
    with (
        patch("tfc.ee_gating.check_ee_feature", return_value=None),
        patch(f"{tool_module}._source_is_visible", return_value=True),
        patch(f"{tool_module}._usage_refusal", return_value=None),
        patch(
            "ee.agenthub.eval_orchestrator.utils.gather_available_resources",
            return_value=resources,
        ) as gather,
        patch(
            "ee.agenthub.eval_orchestrator.utils.build_input_summary",
            return_value="SPAN: synthetic",
        ),
        patch("ee.agenthub.eval_orchestrator.EvalScout") as scout,
        patch("ee.agenthub.eval_orchestrator.EvalOrchestrator") as orchestrator,
    ):
        scout.return_value.run.return_value = {}
        orchestrator.return_value.run.return_value = output
        result = EvaluateWithAgentTool().run(
            {
                "source_id": str(uuid.uuid4()),
                "input_scope": "span",
                "criteria": "Is the reply polite?",
            },
            context,
        )

    assert not result.is_error, result.content
    gather.assert_called_once()
    assert gather.call_args.kwargs["context"] is context
    orchestrator.assert_called_once()
    eval_config = orchestrator.call_args.kwargs["eval_config"]
    assert isinstance(eval_config, EvalConfig)
    assert eval_config.caller_context is context
    assert eval_config.available_resources is resources
