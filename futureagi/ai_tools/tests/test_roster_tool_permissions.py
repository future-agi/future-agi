"""Permission and support-session checks for assistant roster and profile tools."""

import dataclasses
import uuid

import pytest

from ai_tools.base import ToolContext
from ai_tools.tests.conftest import run_tool
from ai_tools.tests.test_user_tools import (
    _acting_context,
    _member_in_the_organization,
    _member_with_an_admin_seat,
)
from ai_tools.tools.users._membership import (
    ORG_ROSTER_DENIED_MESSAGE,
    SUPPORT_SESSION_MESSAGE,
    WORKSPACE_ROSTER_DENIED_MESSAGE,
)


def _other_workspace(tool_context, *, name="Roster Other Workspace"):
    from accounts.models.workspace import Workspace

    return Workspace.objects.create(
        name=name,
        organization=tool_context.organization,
        is_default=False,
        is_active=True,
        created_by=tool_context.user,
    )


def _viewer_context(tool_context):
    from accounts.tests.test_rbac_regressions import _make_workspace_user
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    viewer = _make_workspace_user(
        tool_context.organization,
        tool_context.workspace,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.WORKSPACE_VIEWER,
        prefix="roster-viewer",
    )
    return ToolContext(
        user=viewer,
        organization=tool_context.organization,
        workspace=tool_context.workspace,
        support_session=False,
    )


def _workspace_admin_context(tool_context):
    seat_admin = _member_with_an_admin_seat(tool_context)
    return ToolContext(
        user=seat_admin,
        organization=tool_context.organization,
        workspace=tool_context.workspace,
        support_session=False,
    )


def _assert_denied(result, *, expected_message, hidden_values=()):
    assert result.is_error, result.content
    assert result.error_code == "PERMISSION_DENIED", result.content
    assert expected_message in result.content
    assert not result.data
    for value in hidden_values:
        assert str(value) not in result.content


ROSTER_DENIAL_CASES = [
    ("list_users", lambda ctx, target, other: {}, ORG_ROSTER_DENIED_MESSAGE),
    (
        "list_users",
        lambda ctx, target, other: {"workspace_id": str(ctx.workspace.id)},
        WORKSPACE_ROSTER_DENIED_MESSAGE,
    ),
    ("list_org_members", lambda ctx, target, other: {}, ORG_ROSTER_DENIED_MESSAGE),
    (
        "list_workspace_members",
        lambda ctx, target, other: {},
        WORKSPACE_ROSTER_DENIED_MESSAGE,
    ),
    (
        "list_workspace_members",
        lambda ctx, target, other: {"workspace_id": str(ctx.workspace.id)},
        WORKSPACE_ROSTER_DENIED_MESSAGE,
    ),
    (
        "get_user",
        lambda ctx, target, other: {"user_id": str(target.id)},
        ORG_ROSTER_DENIED_MESSAGE,
    ),
    (
        "get_user",
        lambda ctx, target, other: {"user_id": str(ctx.user.id)},
        ORG_ROSTER_DENIED_MESSAGE,
    ),
    (
        "get_user_permissions",
        lambda ctx, target, other: {"user_id": str(target.id)},
        WORKSPACE_ROSTER_DENIED_MESSAGE,
    ),
    (
        "get_user_permissions",
        lambda ctx, target, other: {"workspace_id": str(other.id)},
        WORKSPACE_ROSTER_DENIED_MESSAGE,
    ),
]
ROSTER_DENIAL_IDS = [
    "list_users_org",
    "list_users_own_ws",
    "list_org_members",
    "list_workspace_members_default",
    "list_workspace_members_explicit",
    "get_user_other",
    "get_user_self",
    "get_user_permissions_other",
    "get_user_permissions_other_ws",
]


@pytest.mark.parametrize(
    ("tool_name", "params_for", "expected_message"),
    ROSTER_DENIAL_CASES,
    ids=ROSTER_DENIAL_IDS,
)
def test_a_viewer_is_refused_on_every_roster_tool(
    tool_context, tool_name, params_for, expected_message
):
    actor = _viewer_context(tool_context)
    target = _member_in_the_organization(tool_context)
    other = _other_workspace(tool_context)

    result = run_tool(tool_name, params_for(actor, target, other), actor)

    _assert_denied(
        result,
        expected_message=expected_message,
        hidden_values=(target.email, tool_context.user.email, other.name),
    )


@pytest.mark.parametrize(
    ("tool_name", "params_for", "expected_message"),
    ROSTER_DENIAL_CASES,
    ids=ROSTER_DENIAL_IDS,
)
def test_a_plain_member_is_refused_on_every_roster_tool(
    tool_context, tool_name, params_for, expected_message
):
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    # Even with a stale legacy Owner role on User, an active Member level stays denied.
    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.OWNER, level=Level.MEMBER
    )
    target = _member_in_the_organization(tool_context)
    other = _other_workspace(tool_context)

    result = run_tool(tool_name, params_for(actor, target, other), actor)

    _assert_denied(
        result,
        expected_message=expected_message,
        hidden_values=(target.email, tool_context.user.email, other.name),
    )


def test_a_plain_member_can_check_their_own_workspace_permissions(tool_context):
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.MEMBER, level=Level.MEMBER
    )

    result = run_tool("get_user_permissions", {}, actor)

    assert not result.is_error, result.content
    assert result.data["user_id"] == str(actor.user.id)
    assert result.data["workspace_id"] == str(tool_context.workspace.id)


def test_a_member_with_workspace_admin_seat_lists_own_workspace_only(tool_context):
    actor = _workspace_admin_context(tool_context)
    target = _member_in_the_organization(tool_context)
    other = _other_workspace(tool_context)

    own_users = run_tool(
        "list_users", {"workspace_id": str(tool_context.workspace.id)}, actor
    )
    assert not own_users.is_error, own_users.content
    listed_ids = {row["id"] for row in own_users.data["users"]}
    assert str(target.id) in listed_ids

    own_ws = run_tool(
        "list_workspace_members",
        {"workspace_id": str(tool_context.workspace.id)},
        actor,
    )
    assert not own_ws.is_error, own_ws.content
    assert own_ws.data["workspace_id"] == str(tool_context.workspace.id)

    own_perms = run_tool(
        "get_user_permissions",
        {"user_id": str(target.id), "workspace_id": str(tool_context.workspace.id)},
        actor,
    )
    assert not own_perms.is_error, own_perms.content
    assert own_perms.data["user_id"] == str(target.id)

    # Another workspace, nonexistent workspace, and org-wide roster tools stay denied.
    for ws_id in (other.id, uuid.uuid4()):
        for tool_name in ("list_users", "list_workspace_members"):
            denied = run_tool(tool_name, {"workspace_id": str(ws_id)}, actor)
            _assert_denied(
                denied,
                expected_message=WORKSPACE_ROSTER_DENIED_MESSAGE,
                hidden_values=(target.email, other.name),
            )
        denied_perms = run_tool(
            "get_user_permissions",
            {"user_id": str(target.id), "workspace_id": str(ws_id)},
            actor,
        )
        _assert_denied(
            denied_perms,
            expected_message=WORKSPACE_ROSTER_DENIED_MESSAGE,
            hidden_values=(target.email, other.name),
        )

    for tool_name, params in (
        ("list_users", {}),
        ("list_org_members", {}),
        ("get_user", {"user_id": str(target.id)}),
    ):
        denied_org = run_tool(tool_name, params, actor)
        _assert_denied(
            denied_org,
            expected_message=ORG_ROSTER_DENIED_MESSAGE,
            hidden_values=(target.email, tool_context.user.email),
        )


def test_an_org_admin_can_list_org_workspaces_and_profiles(tool_context):
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    actor = _acting_context(
        tool_context,
        legacy_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        level=Level.ADMIN,
    )
    target = _member_in_the_organization(tool_context)
    other = _other_workspace(tool_context)

    org_users = run_tool("list_users", {}, actor)
    assert not org_users.is_error, org_users.content
    assert str(target.id) in {row["id"] for row in org_users.data["users"]}

    org_members = run_tool("list_org_members", {}, actor)
    assert not org_members.is_error, org_members.content
    assert str(target.id) in {row["id"] for row in org_members.data["members"]}

    other_ws_users = run_tool("list_users", {"workspace_id": str(other.id)}, actor)
    assert not other_ws_users.is_error, other_ws_users.content

    other_ws_members = run_tool(
        "list_workspace_members", {"workspace_id": str(other.id)}, actor
    )
    assert not other_ws_members.is_error, other_ws_members.content
    assert other_ws_members.data["workspace_id"] == str(other.id)

    profile = run_tool("get_user", {"user_id": str(target.id)}, actor)
    assert not profile.is_error, profile.content
    assert profile.data["user"]["id"] == str(target.id)

    perms = run_tool(
        "get_user_permissions",
        {"user_id": str(target.id), "workspace_id": str(other.id)},
        actor,
    )
    assert not perms.is_error, perms.content
    assert perms.data["workspace_id"] == str(other.id)


SUPPORT_SESSION_CASES = [
    ("list_users", lambda ctx, target: {}),
    ("list_users", lambda ctx, target: {"workspace_id": str(ctx.workspace.id)}),
    ("list_org_members", lambda ctx, target: {}),
    ("list_workspace_members", lambda ctx, target: {}),
    ("get_user", lambda ctx, target: {"user_id": str(target.id)}),
    ("get_user_permissions", lambda ctx, target: {}),
]
SUPPORT_SESSION_IDS = [
    "list_users_org",
    "list_users_ws",
    "list_org_members",
    "list_workspace_members",
    "get_user",
    "get_user_permissions",
]


@pytest.mark.parametrize("session_flag", [True, None], ids=["support", "unset"])
@pytest.mark.parametrize(
    ("tool_name", "params_for"),
    SUPPORT_SESSION_CASES,
    ids=SUPPORT_SESSION_IDS,
)
def test_a_support_session_is_refused_on_every_roster_tool(
    tool_context, tool_name, params_for, session_flag
):
    target = _member_in_the_organization(tool_context)
    support = dataclasses.replace(tool_context, support_session=session_flag)

    result = run_tool(tool_name, params_for(support, target), support)

    _assert_denied(
        result,
        expected_message=SUPPORT_SESSION_MESSAGE,
        hidden_values=(target.email, tool_context.user.email),
    )


@pytest.mark.parametrize(
    ("tool_name", "params_for", "expected_message"),
    [
        ("list_users", lambda ctx, target: {}, ORG_ROSTER_DENIED_MESSAGE),
        (
            "list_users",
            lambda ctx, target: {"workspace_id": str(ctx.workspace.id)},
            WORKSPACE_ROSTER_DENIED_MESSAGE,
        ),
        ("list_org_members", lambda ctx, target: {}, ORG_ROSTER_DENIED_MESSAGE),
        (
            "list_workspace_members",
            lambda ctx, target: {},
            WORKSPACE_ROSTER_DENIED_MESSAGE,
        ),
        (
            "get_user",
            lambda ctx, target: {"user_id": str(target.id)},
            ORG_ROSTER_DENIED_MESSAGE,
        ),
        (
            "get_user_permissions",
            lambda ctx, target: {},
            WORKSPACE_ROSTER_DENIED_MESSAGE,
        ),
    ],
    ids=SUPPORT_SESSION_IDS,
)
def test_a_removed_org_member_is_refused_even_with_stale_workspace_admin_seat(
    tool_context, tool_name, params_for, expected_message
):
    from accounts.models.organization_membership import OrganizationMembership
    from tfc.constants.roles import OrganizationRoles

    target = _member_in_the_organization(tool_context)
    removed = _member_with_an_admin_seat(tool_context)
    removed.organization_role = OrganizationRoles.OWNER
    removed.save(update_fields=["organization_role"])
    OrganizationMembership._base_manager.filter(
        user=removed, organization=tool_context.organization
    ).update(is_active=False)
    actor = ToolContext(
        user=removed,
        organization=tool_context.organization,
        workspace=tool_context.workspace,
        support_session=False,
    )

    result = run_tool(tool_name, params_for(actor, target), actor)

    _assert_denied(
        result,
        expected_message=expected_message,
        hidden_values=(target.email, tool_context.user.email),
    )
